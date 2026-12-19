"""Acceptance coverage for deeper team and organization governance."""

from contextlib import ExitStack, closing, contextmanager
from io import BytesIO
import json
import secrets
import sqlite3
import subprocess
import threading
import time
from types import SimpleNamespace
from uuid import uuid4

from flask import Flask
from PIL import Image
import pytest

from governance_errors import PolicyIntegrityError
import team_sharing_policy
import team_accounts
import team_ai_policy
import organization
import facebook_upload
import library_audio
import library_editing
import library_thumbnail
import library_versions
import local_model
import social_publication
import timeline_jobs
from catalog import video_version_key
from cueporch import dump
from institution import create_app
from organization import WorkspaceSharingPolicy
from test_library_recording_audio import make_fixture
from test_organization_directory import _app, _headers, _workspace


OWNER = "primary-owner-governance-matrix"
ORIGIN = "https://governance.test"
PASSWORD = "Governance matrix fixture password"
TEAM = {"X-CuePorch-Team": "1"}
SESSION = TEAM | {"Authorization": "Bearer team-session"}
MANAGER_ROLES = ("owner", "admin")
ROLE_CAPABILITIES = {
    "owner": ["upload", "details", "media", "publish", "live", "comment", "folders"],
    "admin": ["upload", "details", "media", "publish", "live", "comment", "folders"],
    "contributor_plus": ["upload", "details", "media", "publish", "live", "comment"],
    "contributor": ["upload", "details", "publish", "comment"],
    "viewer": [],
}


def _manifest(root):
    (root / "objects").mkdir(parents=True)
    dump(root / "manifest.json", dict(institution="station", schema=1, works=[]))


def _request(client, method, path, status=200, headers=TEAM, origin=ORIGIN, **kwargs):
    response = client.open(path, method=method, base_url=origin, headers=headers, **kwargs)
    assert response.status_code == status, response.get_data(as_text=True)
    return response.get_json() if response.is_json else response


def _close(app, stack):
    for name, stop in list(app.extensions.items()):
        if name.startswith("stop_") and callable(stop):
            stack.callback(stop)


def _defer_timeline_editor(monkeypatch):
    created = []

    class DeferredThread:
        def __init__(self, target, name=None, daemon=None):
            self.thread = threading.Thread(target=target, name=name, daemon=daemon)

        def start(self):
            pass

        def is_alive(self):
            return self.thread.is_alive()

        def join(self, timeout=None):
            if self.thread.is_alive():
                self.thread.join(timeout)

        def run(self):
            self.thread.start()

    def factory(*args, **kwargs):
        if kwargs.get("name") == "CuePorch editor":
            worker = DeferredThread(*args, **kwargs)
            created.append(worker)
            return worker
        return threading.Thread(*args, **kwargs)

    monkeypatch.setattr("local_model.Thread", factory)
    return created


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
        "/desktop/api/organization", headers=_headers(OWNER), json={"name": "Governance org"},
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
    return home, workspace, org_client, app, operator, auth, collection


def _member(app, operator, auth, name, role="contributor", *, owner=False, email=None):
    address = email or f"{name.lower().replace(' ', '-')}@governance.test"
    invitation = _request(
        operator, "POST", "/api/team/invitations", 201, auth,
        json={"email": address, "role": role, "send_email": False},
    )
    client = app.test_client()
    joined = _request(
        client, "POST", "/api/team/join", 201,
        json={
            "invitation": invitation["path"].split("#", 1)[1],
            "name": name,
            "password": PASSWORD,
        },
    )
    if owner:
        _request(
            operator, "PUT", f"/api/team/owner/{joined['id']}", 204, auth,
            json={"previous": None},
        )
    return client, joined


def _upload_operator(operator, auth, fixture, title):
    with fixture.open("rb") as stream:
        response = operator.post(
            "/api/library/uploads", base_url=ORIGIN, headers=auth,
            data={"file": (stream, title + ".mp4"), "upload_id": str(uuid4())},
        )
    assert response.status_code == 201, response.get_data(as_text=True)
    return response.json["id"]


def _upload_member(client, fixture, title, status=201):
    with fixture.open("rb") as stream:
        response = client.post(
            "/api/team/uploads", base_url=ORIGIN, headers=SESSION,
            data={"file": (stream, title + ".mp4"), "upload_id": str(uuid4())},
        )
    assert response.status_code == status, response.get_data(as_text=True)
    return response


def _folder(operator, auth, name, parent=None):
    return _request(
        operator, "POST", "/api/library/folders", 201, auth,
        json={"name": name, "parent": parent, "color": "#3266aa"},
    )["id"]


def _place(operator, auth, works, folder):
    _request(
        operator, "PUT", "/api/library/placement", 204, auth,
        json={"works": works, "folder": folder},
    )


def _rule(modes, *, domains=True, outbound=True, file_links=True):
    return {
        "modes": list(modes),
        "domains": domains,
        "outbound": outbound,
        "file_links": file_links,
    }


def _open_rule():
    return _rule(team_sharing_policy.MODES)


def _set_policy(operator, auth, rules, *, scopes=None, status=200):
    current = _request(operator, "GET", "/api/team/sharing-policy", headers=auth)
    body = {"revision": current["revision"], "rules": rules}
    if scopes is not None:
        body["scopes"] = scopes
    return _request(operator, "PUT", "/api/team/sharing-policy", status, auth, json=body)


def _work_grant(operator, auth, member_id, work_id, body, *, status=204):
    return _request(
        operator, "PUT", f"/api/team/members/{member_id}/works/{work_id}", status, auth,
        json=body,
    )


def _work_details_body(title="Governance title"):
    return {
        "title": title,
        "description": "Governance details fixture",
        "tags": [],
        "categories": [],
        "credits": [],
        "license": None,
        "rating": "unrated",
        "content": [],
        "advertisement": False,
        "realistic_ai": False,
    }


def _version(collection, uid):
    manifest = json.loads((collection / "manifest.json").read_text(encoding="utf8"))
    work = next(item for item in manifest["works"] if item["id"] == uid)
    return video_version_key(work)


def test_role_capability_matrix_and_legacy_grants(tmp_path, monkeypatch):
    home, workspace, org_client, app, operator, auth, collection = _setup(tmp_path, monkeypatch)
    fixture = tmp_path / "matrix.mp4"
    make_fixture(fixture)
    with ExitStack() as cleanup:
        _close(app, cleanup)
        owner, _ = _member(app, operator, auth, "Owner", "admin", owner=True)
        admin, _ = _member(app, operator, auth, "Administrator", "admin")
        plus, plus_record = _member(app, operator, auth, "Contributor Plus", "contributor_plus")
        contributor, contributor_record = _member(app, operator, auth, "Contributor", "contributor")
        viewer, viewer_record = _member(app, operator, auth, "Viewer", "viewer")
        clients = {
            "owner": owner,
            "admin": admin,
            "contributor_plus": plus,
            "contributor": contributor,
            "viewer": viewer,
        }

        for role, client in clients.items():
            account = _request(client, "GET", "/api/team/account", headers=SESSION)
            assert account["role"] == role
            assert account["role_capabilities"] == ROLE_CAPABILITIES[role]
            assert account["capabilities"] == ROLE_CAPABILITIES[role]
            expected = 200 if role in MANAGER_ROLES else 403
            _request(client, "GET", "/api/team/members", expected, SESSION)

        for role, client in clients.items():
            response = _upload_member(client, fixture, f"Matrix {role}", 201 if role != "viewer" else 403)
            if role != "viewer":
                assert response.json["visibility"] == "private"

        uid = _upload_operator(operator, auth, fixture, "Legacy work")
        version = _version(collection, uid)

        _work_grant(operator, auth, viewer_record["id"], uid, {"permission": "comment"})
        account = _request(viewer, "GET", "/api/team/account", headers=SESSION)
        assert account["role"] == "viewer"
        assert account["role_capabilities"] == []
        assert account["capabilities"] == ["comment"]
        comments = _request(viewer, "GET", f"/team/video/{uid}/comments/{version}", headers=SESSION)
        assert comments["comments"] == []
        _request(
            viewer, "POST", f"/team/video/{uid}/comments/{version}", 201, SESSION,
            json={"body": "Viewer comment", "seconds": 1.0},
        )
        _request(viewer, "PUT", f"/api/library/work/{uid}/details", 404, SESSION,
                 json=_work_details_body())
        _request(viewer, "GET", f"/api/library/work/{uid}/timeline", 404, SESSION)
        _request(viewer, "PUT", f"/api/library/work/{uid}/privacy", 404, SESSION,
                 json={"visibility": "unlisted", "embed": "anywhere"})
        _request(viewer, "GET", f"/api/library/work/{uid}/file-links", 404, SESSION)
        invalid = _work_grant(
            operator, auth, viewer_record["id"], uid,
            {"permission": "view", "capabilities": ["details"]}, status=400,
        )
        assert "Viewers can only be granted comment access." in invalid.get_data(as_text=True)
        viewer_legacy_edit = _work_grant(
            operator, auth, viewer_record["id"], uid, {"permission": "edit"}, status=400,
        )
        assert "Viewers can only be granted comment access." in viewer_legacy_edit.get_data(as_text=True)
        with closing(sqlite3.connect(tmp_path / "station.sqlite")) as con:
            stored = con.execute(
                "SELECT permission,can_comment,capabilities FROM team_work_grant WHERE member=? AND work=?",
                (viewer_record["id"], uid),
            ).fetchone()
        assert stored[0] == "view" and stored[1] == 1 and json.loads(stored[2]) == ["comment"]
        assert _request(viewer, "GET", "/api/team/account", headers=SESSION)["capabilities"] == ["comment"]
        _request(viewer, "PUT", f"/api/library/work/{uid}/details", 404, SESSION,
                 json=_work_details_body())

        open_rule = _open_rule()
        _set_policy(operator, auth, {"admin": _open_rule(), "contributor": _open_rule()})

        _work_grant(operator, auth, contributor_record["id"], uid, {"permission": "edit"})
        _request(contributor, "PUT", f"/api/library/work/{uid}/details", 200, SESSION,
                 json=_work_details_body("Legacy contributor edit"))
        privacy = _request(
            contributor, "PUT", f"/api/library/work/{uid}/privacy", 200, SESSION,
            json={"visibility": "unlisted", "embed": "anywhere"},
        )
        assert privacy["visibility"] == "unlisted"
        _request(contributor, "GET", f"/api/library/work/{uid}/file-links", 200, SESSION)
        _request(contributor, "GET", f"/api/library/work/{uid}/timeline", 404, SESSION)

        _work_grant(operator, auth, contributor_record["id"], uid,
                    {"permission": "view", "capabilities": ["details"]})
        _request(contributor, "PUT", f"/api/library/work/{uid}/details", 200, SESSION,
                 json=_work_details_body("Explicit details"))
        _request(contributor, "GET", f"/api/library/work/{uid}/timeline", 404, SESSION)
        _request(contributor, "PUT", f"/api/library/work/{uid}/privacy", 404, SESSION,
                 json={"visibility": "unlisted", "embed": "anywhere"})
        _request(contributor, "GET", f"/api/library/work/{uid}/file-links", 404, SESSION)
        _request(contributor, "GET", f"/team/video/{uid}/comments/{version}", 404, SESSION)

        _work_grant(operator, auth, contributor_record["id"], uid,
                    {"permission": "view", "capabilities": ["publish"]})
        _request(contributor, "PUT", f"/api/library/work/{uid}/privacy", 200, SESSION,
                 json={"visibility": "unlisted", "embed": "anywhere"})
        _request(contributor, "GET", f"/api/library/work/{uid}/file-links", 200, SESSION)
        _request(contributor, "PUT", f"/api/library/work/{uid}/details", 404, SESSION,
                 json=_work_details_body("Denied"))
        _request(contributor, "GET", f"/api/library/work/{uid}/timeline", 404, SESSION)

        _work_grant(operator, auth, contributor_record["id"], uid,
                    {"permission": "view", "capabilities": ["media"]})
        _request(contributor, "GET", f"/api/library/work/{uid}/timeline", 200, SESSION)
        _request(contributor, "PUT", f"/api/library/work/{uid}/details", 404, SESSION,
                 json=_work_details_body("Denied"))
        _request(contributor, "PUT", f"/api/library/work/{uid}/privacy", 404, SESSION,
                 json={"visibility": "unlisted", "embed": "anywhere"})

        _work_grant(operator, auth, contributor_record["id"], uid,
                    {"permission": "view", "capabilities": ["comment"]})
        _request(contributor, "POST", f"/team/video/{uid}/comments/{version}", 201, SESSION,
                 json={"body": "Contributor comment", "seconds": 1.0})
        _request(contributor, "PUT", f"/api/library/work/{uid}/details", 404, SESSION,
                 json=_work_details_body("Denied"))

        for role in ("owner", "admin", "contributor_plus"):
            _request(clients[role], "POST", "/api/event-series", 201, SESSION, json={})
        for role in ("contributor", "viewer"):
            _request(clients[role], "POST", "/api/event-series", 403, SESSION, json={})

        group = _request(
            operator, "POST", "/api/team/groups", 201, auth,
            json={
                "name": "Plus group",
                "members": [viewer_record["id"]],
                "folders": [],
                "default_role": "contributor_plus",
            },
        )
        roster = _request(operator, "GET", "/api/team/members", headers=auth)["members"]
        elevated = next(item for item in roster if item["id"] == viewer_record["id"])
        assert elevated["effective_role"] == "contributor_plus"
        account = _request(viewer, "GET", "/api/team/account", headers=SESSION)
        assert account["role"] == "contributor_plus"
        assert account["role_capabilities"] == ROLE_CAPABILITIES["contributor_plus"]
        _upload_member(viewer, fixture, "Elevated viewer upload", 201)
        _request(
            operator, "DELETE", f"/api/team/groups/{group['id']}", 204, auth,
            json={"revision": group["revision"]},
        )
        assert _request(viewer, "GET", "/api/team/account", headers=SESSION)["role"] == "viewer"

        folder = _folder(operator, auth, "Group managed root")
        folder_group = _request(
            admin, "POST", "/api/team/groups", 201, SESSION,
            json={
                "name": "Folder capability group",
                "members": [contributor_record["id"]],
                "folders": [folder],
                "folder_capabilities": {folder: ["details", "folders"]},
            },
        )
        groups = _request(admin, "GET", "/api/team/groups", headers=SESSION)["groups"]
        saved = next(item for item in groups if item["id"] == folder_group["id"])
        assert saved["folder_capabilities"][folder] == ["details", "folders"]
        library = _request(contributor, "GET", "/api/team/library", headers=SESSION)
        assert folder in {item["id"] for item in library["folders"]}
        child = _request(
            contributor, "POST", f"/api/team/folders/{folder}/subfolders", 201, SESSION,
            json={"name": "Group child", "color": "#3277bb"},
        )["id"]
        _request(
            contributor, "PUT", f"/api/team/folders/{child}/details", 200, SESSION,
            json={"name": "Group child renamed", "color": "#3277bb"},
        )
        _request(
            admin, "DELETE", f"/api/team/groups/{folder_group['id']}", 204, SESSION,
            json={"revision": folder_group["revision"]},
        )
        _request(
            contributor, "POST", f"/api/team/folders/{folder}/subfolders", 404, SESSION,
            json={"name": "After removal", "color": "#3277bb"},
        )


def test_folder_management_permissions_and_inheritance(tmp_path, monkeypatch):
    home, workspace, org_client, app, operator, auth, collection = _setup(tmp_path, monkeypatch)
    fixture = tmp_path / "folders.mp4"
    make_fixture(fixture)
    with ExitStack() as cleanup:
        _close(app, cleanup)
        manager, _ = _member(app, operator, auth, "Folder Administrator", "admin")
        contributor, contributor_record = _member(app, operator, auth, "Folder Contributor", "contributor")
        details_only, details_record = _member(app, operator, auth, "Details Contributor", "contributor")
        viewer, viewer_record = _member(app, operator, auth, "Folder Viewer", "viewer")

        root = _folder(operator, auth, "Governance root")
        child = _folder(operator, auth, "Governance child", root)
        outside = _folder(operator, auth, "Governance outside")
        first = _upload_operator(operator, auth, fixture, "Folder first")
        second = _upload_operator(operator, auth, fixture, "Folder second")
        third = _upload_operator(operator, auth, fixture, "Folder third")
        fourth = _upload_operator(operator, auth, fixture, "Folder fourth")
        _place(operator, auth, [first], root)
        _place(operator, auth, [second], child)
        _place(operator, auth, [third], outside)

        _request(
            operator, "PUT", f"/api/team/members/{contributor_record['id']}/folders/{root}", 204, auth,
            json={"permission": "view", "capabilities": ["details", "folders"]},
        )
        library = _request(contributor, "GET", "/api/team/library", headers=SESSION)
        works = {item["id"]: item for item in library["works"]}
        assert works[first]["managed_folder"] == root
        assert works[second]["managed_folder"] == child
        assert third not in works and fourth not in works
        folders = {item["id"]: item for item in library["folders"]}
        assert folders[root]["can_delete"] is False
        assert folders[child]["can_delete"] is True
        assert outside not in folders

        new_child = _request(
            contributor, "POST", f"/api/team/folders/{root}/subfolders", 201, SESSION,
            json={"name": "Member child", "color": "#3277bb"},
        )["id"]
        _request(
            contributor, "PUT", f"/api/team/folders/{child}/details", 200, SESSION,
            json={"name": "Renamed child", "color": "#3277bb"},
        )
        _request(
            contributor, "PUT", f"/api/team/folders/{root}/details", 200, SESSION,
            json={"name": "Renamed root", "color": "#3266aa"},
        )
        _request(
            contributor, "POST", f"/api/team/folders/{outside}/subfolders", 404, SESSION,
            json={"name": "Outside child", "color": "#3277bb"},
        )
        _request(
            contributor, "PUT", f"/api/team/folders/{outside}/details", 404, SESSION,
            json={"name": "Outside rename", "color": "#3277bb"},
        )

        move = "/api/team/folders/placement"
        _request(contributor, "PUT", move, 204, SESSION, json={"works": [first], "folder": child})
        _request(contributor, "PUT", move, 204, SESSION, json={"works": [second], "folder": root})
        _request(contributor, "PUT", move, 404, SESSION, json={"works": [third], "folder": root})
        _request(contributor, "PUT", move, 404, SESSION, json={"works": [fourth], "folder": root})
        _request(contributor, "PUT", move, 404, SESSION, json={"works": [first], "folder": outside})

        deleted = _request(
            contributor, "POST", "/api/team/folders/recently-deleted", 202, SESSION,
            json={"kind": "work", "items": [second]},
        )
        assert deleted["queued"] == 1
        _request(
            contributor, "POST", "/api/team/folders/recently-deleted", 404, SESSION,
            json={"kind": "work", "items": [third]},
        )
        temporary = _request(
            contributor, "POST", f"/api/team/folders/{root}/subfolders", 201, SESSION,
            json={"name": "Temporary child", "color": "#3277bb"},
        )["id"]
        folder_deleted = _request(
            contributor, "POST", "/api/team/folders/recently-deleted", 202, SESSION,
            json={"kind": "folder", "items": [temporary]},
        )
        assert folder_deleted["queued"] == 1
        _request(
            contributor, "POST", "/api/team/folders/recently-deleted", 404, SESSION,
            json={"kind": "folder", "items": [root]},
        )

        _request(
            operator, "PUT", f"/api/team/members/{details_record['id']}/folders/{root}", 204, auth,
            json={"permission": "view", "capabilities": ["details"]},
        )
        details_library = _request(details_only, "GET", "/api/team/library", headers=SESSION)
        details_works = {item["id"]: item for item in details_library["works"]}
        assert first in details_works and details_works[first]["managed_folder"] is None
        assert details_library["folders"] == []
        _request(
            details_only, "POST", f"/api/team/folders/{root}/subfolders", 404, SESSION,
            json={"name": "Denied child", "color": "#3277bb"},
        )
        _request(details_only, "PUT", move, 404, SESSION, json={"works": [first], "folder": root})
        _request(details_only, "GET", f"/api/library/folders/{root}/privacy", 404, SESSION)
        _request(
            details_only, "PUT", f"/api/library/folders/{root}/privacy", 404, SESSION,
            json={"enabled": True, "visibility": "private", "embed": "disabled"},
        )
        _request(details_only, "PUT", f"/api/library/work/{first}/details", 200, SESSION,
                 json=_work_details_body("Inherited details edit"))
        _request(details_only, "GET", f"/api/library/work/{first}/timeline", 404, SESSION)
        _request(details_only, "PUT", f"/api/library/work/{first}/privacy", 404, SESSION,
                 json={"visibility": "unlisted", "embed": "anywhere"})

        folder_privacy = _request(contributor, "GET", f"/api/library/folders/{root}/privacy", headers=SESSION)
        assert folder_privacy["enabled"] is False
        _request(
            contributor, "PUT", f"/api/library/folders/{root}/privacy", 403, SESSION,
            json={"enabled": True, "visibility": "private", "embed": "disabled"},
        )
        _request(
            operator, "PUT", f"/api/team/members/{contributor_record['id']}/folders/{root}", 204, auth,
            json={"permission": "view", "capabilities": ["details", "folders", "publish"]},
        )
        saved_privacy = _request(
            contributor, "PUT", f"/api/library/folders/{root}/privacy", 200, SESSION,
            json={"enabled": True, "visibility": "private", "embed": "disabled"},
        )
        assert saved_privacy["enabled"] is True
        _request(contributor, "GET", f"/api/library/folders/{outside}/privacy", 404, SESSION)
        _request(
            contributor, "PUT", f"/api/library/folders/{outside}/privacy", 404, SESSION,
            json={"enabled": True, "visibility": "private", "embed": "disabled"},
        )

        viewer_manage = _request(
            operator, "PUT", f"/api/team/members/{viewer_record['id']}/folders/{root}", 400, auth,
            json={"permission": "manage"},
        )
        assert "Only contributors or administrators can manage folders." in viewer_manage.get_data(as_text=True)
        viewer_explicit = _request(
            operator, "PUT", f"/api/team/members/{viewer_record['id']}/folders/{root}", 400, auth,
            json={"permission": "view", "capabilities": ["folders"]},
        )
        assert "Viewers can only be granted comment access." in viewer_explicit.get_data(as_text=True)
        viewer_legacy_edit = _request(
            operator, "PUT", f"/api/team/members/{viewer_record['id']}/folders/{root}", 400, auth,
            json={"permission": "edit"},
        )
        assert "Viewers can only be granted comment access." in viewer_legacy_edit.get_data(as_text=True)
        with closing(sqlite3.connect(tmp_path / "station.sqlite")) as con:
            assert con.execute(
                "SELECT 1 FROM team_folder_grant WHERE member=? AND folder=?",
                (viewer_record["id"], root),
            ).fetchone() is None
        _request(
            operator, "PUT", f"/api/team/members/{viewer_record['id']}/folders/{root}", 204, auth,
            json={"permission": "comment"},
        )
        with closing(sqlite3.connect(tmp_path / "station.sqlite")) as con:
            stored = con.execute(
                "SELECT permission,can_manage,can_comment,capabilities FROM team_folder_grant "
                "WHERE member=? AND folder=?",
                (viewer_record["id"], root),
            ).fetchone()
        assert stored[0] == "view" and stored[1] == 0 and stored[2] == 1
        assert json.loads(stored[3]) == ["comment"]

        group = _request(
            manager, "POST", "/api/team/groups", 201, SESSION,
            json={
                "name": "Outside folder group",
                "members": [details_record["id"]],
                "folders": [outside],
                "folder_capabilities": {outside: ["details", "folders"]},
            },
        )
        _request(
            details_only, "POST", f"/api/team/folders/{outside}/subfolders", 201, SESSION,
            json={"name": "Group managed child", "color": "#3277bb"},
        )
        _request(
            manager, "DELETE", f"/api/team/groups/{group['id']}", 204, SESSION,
            json={"revision": group["revision"]},
        )


def test_scoped_sharing_rules_withdrawal_and_org_intersection(tmp_path, monkeypatch):
    home, workspace, org_client, app, operator, auth, collection = _setup(tmp_path, monkeypatch)
    fixture = tmp_path / "sharing.mp4"
    make_fixture(fixture)
    with ExitStack() as cleanup:
        _close(app, cleanup)
        admin, _ = _member(app, operator, auth, "Scoped Administrator", "admin")
        plus, plus_record = _member(app, operator, auth, "Scoped Plus", "contributor_plus")
        contributor, contributor_record = _member(app, operator, auth, "Scoped Contributor", "contributor")
        viewer, _ = _member(app, operator, auth, "Scoped Viewer", "viewer")

        root = _folder(operator, auth, "Scoped root")
        child = _folder(operator, auth, "Scoped child", root)
        other = _folder(operator, auth, "Scoped other")
        first = _upload_operator(operator, auth, fixture, "Scoped first")
        second = _upload_operator(operator, auth, fixture, "Scoped second")
        third = _upload_operator(operator, auth, fixture, "Scoped third")
        _place(operator, auth, [first], root)
        _place(operator, auth, [second], child)
        _place(operator, auth, [third], other)

        open_rule = _open_rule()
        current = _request(operator, "GET", "/api/team/sharing-policy", headers=auth)
        for bad_rules in (
            {"admin": open_rule},
            {"admin": open_rule, "contributor": open_rule, "guest": open_rule},
            {"admin": open_rule, "contributor": _rule(["unlisted"])},
            {"admin": _rule(["private"]), "contributor": _rule(["private", "public"])},
        ):
            _request(
                operator, "PUT", "/api/team/sharing-policy", 400, auth,
                json={"revision": current["revision"], "rules": bad_rules},
            )
        bad_scope_cases = (
            {"missing-folder": {"contributor": open_rule}},
            {root: {"owner": open_rule}},
            {root: {"admin": _rule(["private"]), "contributor": _rule(["private", "public"])}},
            {root: {"contributor": _rule(["private"])}, "folder:" + root: {"contributor": _rule(["private", "public"])}},
            {root: {"contributor": _rule(["private"])}, "folder:" + root: {"contributor": _rule(["private"])}},
            {root: {"contributor_plus": _rule(["private"]), "viewer": _rule(["private", "unlisted"])}},
        )
        for bad_scopes in bad_scope_cases:
            _request(
                operator, "PUT", "/api/team/sharing-policy", 400, auth,
                json={
                    "revision": current["revision"],
                    "rules": {"admin": open_rule, "contributor": open_rule},
                    "scopes": bad_scopes,
                },
            )
        unchanged = _request(operator, "GET", "/api/team/sharing-policy", headers=auth)
        assert unchanged["revision"] == current["revision"]
        assert "scopes" not in unchanged

        canonical_scopes = {
            root: {"contributor": _rule(["private", "unlisted"])},
            child: {
                "contributor_plus": _rule(["private", "unlisted"]),
                "viewer": _rule(["private"], domains=False, outbound=False, file_links=False),
            },
            other: {"contributor": _rule(["private", "public"])},
        }
        scopes = {
            "folder:" + root: canonical_scopes[root],
            child: canonical_scopes[child],
            other: canonical_scopes[other],
        }
        saved = _set_policy(operator, auth, {"admin": open_rule, "contributor": open_rule}, scopes=scopes)
        assert saved["withdrawn"] == 0
        assert saved["scopes"] == canonical_scopes
        policy = _request(operator, "GET", "/api/team/sharing-policy", headers=auth)
        assert policy["scopes"] == canonical_scopes
        assert {item["id"] for item in policy["folders"]} >= {root, child, other}
        with closing(sqlite3.connect(tmp_path / "station.sqlite")) as con:
            assert {row[0] for row in con.execute("SELECT scope FROM team_sharing_policy_scope")} == {
                root, child, other,
            }

        preserved = _request(
            operator, "PUT", "/api/team/sharing-policy", 200, auth,
            json={"revision": policy["revision"], "rules": policy["rules"]},
        )
        assert preserved["scopes"] == canonical_scopes

        for uid in (first, second, third):
            _work_grant(
                operator, auth, contributor_record["id"], uid,
                {"permission": "view", "capabilities": ["publish"]},
            )
        _request(contributor, "PUT", f"/api/library/work/{first}/privacy", 200, SESSION,
                 json={"visibility": "unlisted", "embed": "anywhere"})
        denied = _request(
            contributor, "PUT", f"/api/library/work/{first}/privacy", 403, SESSION,
            json={"visibility": "public", "embed": "anywhere"},
        )
        assert "This visibility is restricted by the workspace sharing policy." in denied.get_data(as_text=True)
        _request(contributor, "PUT", f"/api/library/work/{second}/privacy", 403, SESSION,
                 json={"visibility": "public", "embed": "anywhere"})
        _request(contributor, "PUT", f"/api/library/work/{third}/privacy", 200, SESSION,
                 json={"visibility": "public", "embed": "anywhere"})

        plus_work = _upload_operator(operator, auth, fixture, "Scoped plus")
        _place(operator, auth, [plus_work], child)
        _work_grant(
            operator, auth, plus_record["id"],
            plus_work, {"permission": "view", "capabilities": ["publish"]},
        )
        _request(plus, "PUT", f"/api/library/work/{plus_work}/privacy", 403, SESSION,
                 json={"visibility": "public", "embed": "anywhere"})
        _request(plus, "PUT", f"/api/library/work/{plus_work}/privacy", 200, SESSION,
                 json={"visibility": "unlisted", "embed": "anywhere"})
        _request(operator, "PUT", f"/api/library/work/{plus_work}/privacy", 200, auth,
                 json={"visibility": "private", "embed": "disabled"})

        narrower = {
            root: {"contributor": _rule(["private"])},
            child: canonical_scopes[child],
            other: canonical_scopes[other],
        }
        withdrawn = _set_policy(operator, auth, {"admin": open_rule, "contributor": open_rule}, scopes=narrower)
        assert withdrawn["withdrawn"] == 1
        stored = _request(operator, "GET", f"/api/library/work/{first}/privacy", headers=auth)
        assert stored["visibility"] == "private"
        audit = _request(operator, "GET", "/api/team/audit", headers=auth)["events"]
        assert any(event["action"] == "sharing_policy_changed"
                   and "videos moved to Private" in event["detail"] for event in audit)

        without_public = _rule(["private", "password", "unlisted", "embed_only"])
        base_withdrawn = _set_policy(
            operator, auth, {"admin": without_public, "contributor": without_public}, scopes=narrower,
        )
        assert base_withdrawn["withdrawn"] >= 1
        assert _request(operator, "GET", f"/api/library/work/{third}/privacy", headers=auth)["visibility"] == "private"

        org_state = _request(org_client, "GET", "/desktop/api/organization", headers=_headers(OWNER))
        revision = org_state["policy"]["revision"]
        org_rules = {
            "admin": open_rule,
            "contributor": _rule(["private", "unlisted"], domains=False, outbound=False, file_links=False),
        }
        org_scopes = {
            "path:/Scoped%20root": {
                "contributor": _rule(["private"], domains=False, outbound=False, file_links=False),
            },
        }
        ai_cap = {"disabled_features": ["caption", "translation"], "result_limit": 1, "viewer_questions": False}
        for bad_ai, message in (
            ({"disabled_features": ["not-real"]}, "Choose listed AI workflows for the organization policy."),
            ({"result_limit": -1}, "Enter an organization AI result limit between 0 and 1,000,000, or leave it blank."),
            ({"viewer_questions": "yes"}, "Choose whether organization viewers can ask video questions."),
        ):
            response = org_client.post(
                "/desktop/api/organization/policy", headers=_headers(OWNER),
                json={"enabled": True, "revision": revision, "rules": org_rules, "ai": bad_ai},
            )
            assert response.status_code == 400, response.get_data(as_text=True)
            assert message in response.get_data(as_text=True)
        bad_role = org_client.post(
            "/desktop/api/organization/policy", headers=_headers(OWNER),
            json={"enabled": True, "revision": revision, "rules": {"owner": open_rule}},
        )
        assert bad_role.status_code == 400
        assert _request(org_client, "GET", "/desktop/api/organization", headers=_headers(OWNER))["policy"]["revision"] == revision

        _set_policy(
            operator, auth, {"admin": open_rule, "contributor": open_rule},
            scopes={root: {"contributor": _rule(team_sharing_policy.MODES)}},
        )
        _request(operator, "PUT", f"/api/library/work/{third}/privacy", 200, auth,
                 json={"visibility": "private", "embed": "disabled"})
        published = org_client.post(
            "/desktop/api/organization/policy", headers=_headers(OWNER),
            json={
                "enabled": True,
                "revision": revision,
                "rules": org_rules,
                "scopes": org_scopes,
                "ai": ai_cap,
            },
        )
        assert published.status_code == 200, published.get_data(as_text=True)
        policy_payload = published.json["policy"]
        assert policy_payload["decision"] == "pending"
        accepted = _request(
            operator, "POST", "/api/team/organization-policy/accept", 200, auth,
            json={"revision": policy_payload["revision"]},
        )
        assert accepted["decision"] == "accepted"
        assert organization.sharing_policy(home, workspace["id"])["decision"] == "accepted"

        denied_org = _request(
            contributor, "PUT", f"/api/library/work/{third}/privacy", 403, SESSION,
            json={"visibility": "public", "embed": "anywhere"},
        )
        assert "This visibility is restricted by the workspace sharing policy." in denied_org.get_data(as_text=True)
        denied_embed = _request(
            contributor, "PUT", f"/api/library/work/{third}/privacy", 403, SESSION,
            json={"visibility": "unlisted", "embed": "anywhere"},
        )
        assert "Changing embed settings is restricted by the workspace sharing policy." in denied_embed.get_data(as_text=True)
        _request(contributor, "PUT", f"/api/library/work/{third}/privacy", 200, SESSION,
                 json={"visibility": "unlisted", "embed": "disabled"})
        _request(contributor, "GET", f"/api/library/work/{third}/file-links", 403, SESSION)
        _request(admin, "GET", f"/api/library/work/{third}/file-links", 200, SESSION)
        _request(admin, "PUT", f"/api/library/work/{third}/privacy", 200, SESSION,
                 json={"visibility": "public", "embed": "anywhere"})
        managed = _request(
            contributor, "PUT", f"/api/library/work/{first}/privacy", 403, SESSION,
            json={"visibility": "unlisted", "embed": "disabled"},
        )
        assert "managed by your workspace administrators" in managed.get_data(as_text=True)

        ai = _request(operator, "GET", "/api/team/ai", headers=auth)
        assert ai["usage"]["limit"] == 1
        settings = ai["settings"]
        settings["result_limit"] = 5
        settings["viewer_questions"] = True
        updated_ai = _request(
            operator, "PUT", "/api/team/ai", 200, auth,
            json={"revision": ai["revision"], "settings": settings},
        )
        assert updated_ai["usage"]["limit"] == 1
        with closing(sqlite3.connect(tmp_path / "station.sqlite")) as con:
            con.row_factory = sqlite3.Row
            assert team_ai_policy.viewer_questions(con) is False
        caption = _request(operator, "GET", f"/api/library/work/{first}/caption-jobs", headers=auth)
        assert caption["available"] is False
        assert caption["restrictions"]["caption"] == "This workflow is disabled by your organization policy."
        caption_denied = _request(
            operator, "POST", f"/api/library/work/{first}/caption-jobs", 403, auth,
            json={"version": _version(collection, first)},
        )
        assert "This workflow is disabled by your organization policy." in caption_denied.get_data(as_text=True)

        withdrawn_org = org_client.post(
            "/desktop/api/organization/policy", headers=_headers(OWNER),
            json={"enabled": False, "revision": policy_payload["revision"]},
        )
        assert withdrawn_org.status_code == 200, withdrawn_org.get_data(as_text=True)
        assert organization.sharing_policy(home, workspace["id"]) is None
        with closing(sqlite3.connect(tmp_path / "station.sqlite")) as con:
            con.row_factory = sqlite3.Row
            assert team_ai_policy.viewer_questions(con) is True
        assert _request(operator, "GET", "/api/team/ai", headers=auth)["usage"]["limit"] == 5
        _request(contributor, "PUT", f"/api/library/work/{third}/privacy", 200, SESSION,
                 json={"visibility": "public", "embed": "anywhere"})
        _request(contributor, "GET", f"/api/library/work/{third}/file-links", 200, SESSION)


def test_corrupt_local_sharing_policy_and_scopes_fail_closed(tmp_path, monkeypatch):
    home, workspace, org_client, app, operator, auth, collection = _setup(tmp_path, monkeypatch)
    fixture = tmp_path / "policy-integrity.mp4"
    make_fixture(fixture)
    with ExitStack() as cleanup:
        _close(app, cleanup)
        contributor, contributor_record = _member(app, operator, auth, "Policy Contributor", "contributor")
        folder = _folder(operator, auth, "Policy integrity folder")
        work = _upload_operator(operator, auth, fixture, "Policy integrity work")
        _place(operator, auth, [work], folder)
        _work_grant(operator, auth, contributor_record["id"], work,
                    {"permission": "view", "capabilities": ["publish"]})
        open_rule = _open_rule()
        policy = _set_policy(
            operator, auth, {"admin": open_rule, "contributor": open_rule},
            scopes={folder: {"contributor": _rule(["private"])}},
        )
        database = tmp_path / "station.sqlite"
        with closing(sqlite3.connect(database)) as con, con:
            con.execute("UPDATE team_sharing_policy SET rules='{broken' WHERE singleton=1")
        with closing(sqlite3.connect(database)) as con:
            con.row_factory = sqlite3.Row
            with pytest.raises(PolicyIntegrityError):
                team_sharing_policy.load(con)
        _request(operator, "GET", "/api/team/sharing-policy", 503, auth)
        denied = _request(
            contributor, "PUT", f"/api/library/work/{work}/privacy", 403, SESSION,
            json={"visibility": "public", "embed": "disabled"},
        )
        assert "This video’s sharing is managed by your workspace administrators." in denied.get_data(as_text=True)

        with closing(sqlite3.connect(database)) as con, con:
            con.execute("UPDATE team_sharing_policy SET rules=? WHERE singleton=1",
                        (json.dumps(policy["rules"]),))
            con.execute("UPDATE team_sharing_policy_scope SET rules='{broken' WHERE scope=?", (folder,))
        with closing(sqlite3.connect(database)) as con:
            con.row_factory = sqlite3.Row
            with pytest.raises(PolicyIntegrityError):
                team_sharing_policy.load_scopes(con)
        _request(operator, "GET", "/api/team/sharing-policy", 503, auth)
        denied_scope = _request(
            contributor, "PUT", f"/api/library/work/{work}/privacy", 403, SESSION,
            json={"visibility": "unlisted", "embed": "disabled"},
        )
        assert "This video’s sharing is managed by your workspace administrators." in denied_scope.get_data(as_text=True)

        with closing(sqlite3.connect(database)) as con, con:
            con.execute(
                "ALTER TABLE team_sharing_policy_scope RENAME TO team_sharing_policy_scope_unavailable"
            )
        with closing(sqlite3.connect(database)) as con:
            con.row_factory = sqlite3.Row
            with pytest.raises(PolicyIntegrityError):
                team_sharing_policy.load_scopes(con)
        _request(operator, "GET", "/api/team/sharing-policy", 503, auth)
        _request(
            contributor, "PUT", f"/api/library/work/{work}/privacy", 403, SESSION,
            json={"visibility": "unlisted", "embed": "disabled"},
        )


def test_corrupt_local_ai_policy_fails_closed(tmp_path, monkeypatch):
    home, workspace, org_client, app, operator, auth, collection = _setup(tmp_path, monkeypatch)
    database = tmp_path / "station.sqlite"
    with ExitStack() as cleanup:
        _close(app, cleanup)
        current = _request(operator, "GET", "/api/team/ai", headers=auth)
        settings = current["settings"]
        settings["result_limit"] = 5
        settings["viewer_questions"] = True
        saved = _request(
            operator, "PUT", "/api/team/ai", 200, auth,
            json={"revision": current["revision"], "settings": settings},
        )
        assert saved["usage"]["limit"] == 5

        with closing(sqlite3.connect(database)) as con, con:
            con.execute("UPDATE team_ai_policy SET settings='{broken' WHERE singleton=1")
        with closing(sqlite3.connect(database)) as con:
            con.row_factory = sqlite3.Row
            with pytest.raises(PolicyIntegrityError):
                team_ai_policy.load(con)
            assert team_ai_policy.viewer_questions(con) is False
            assert team_ai_policy.restriction(con, "caption", None, check_capacity=False)
        _request(operator, "GET", "/api/team/ai", 503, auth)

        invalid_limit = dict(settings, result_limit="bad")
        with closing(sqlite3.connect(database)) as con, con:
            con.execute("UPDATE team_ai_policy SET settings=? WHERE singleton=1",
                        (json.dumps(invalid_limit),))
        with closing(sqlite3.connect(database)) as con:
            con.row_factory = sqlite3.Row
            with pytest.raises(PolicyIntegrityError):
                team_ai_policy.load(con)
            with pytest.raises(PolicyIntegrityError):
                team_ai_policy._stricter_limit(5, "bad")
            assert team_ai_policy.viewer_questions(con) is False
        _request(operator, "GET", "/api/team/ai", 503, auth)

        with closing(sqlite3.connect(database)) as con, con:
            con.execute("ALTER TABLE team_ai_policy RENAME TO team_ai_policy_unavailable")
        with closing(sqlite3.connect(database)) as con:
            con.row_factory = sqlite3.Row
            with pytest.raises(PolicyIntegrityError):
                team_ai_policy.load(con)
            assert team_ai_policy.viewer_questions(con) is False
        _request(operator, "GET", "/api/team/ai", 503, auth)


def test_corrupt_organization_policy_and_ai_cap_fail_closed(tmp_path, monkeypatch):
    home, workspace, org_client, app, operator, auth, collection = _setup(tmp_path, monkeypatch)
    fixture = tmp_path / "organization-policy-integrity.mp4"
    make_fixture(fixture)
    organization_database = home / organization.DATABASE
    station_database = tmp_path / "station.sqlite"
    with ExitStack() as cleanup:
        _close(app, cleanup)
        contributor, contributor_record = _member(
            app, operator, auth, "Organization Policy Contributor", "contributor",
        )
        work = _upload_operator(operator, auth, fixture, "Organization policy integrity")
        open_rule = _open_rule()
        _set_policy(operator, auth, {"admin": open_rule, "contributor": open_rule})
        _work_grant(operator, auth, contributor_record["id"], work,
                    {"permission": "view", "capabilities": ["publish"]})
        current = _request(
            org_client, "GET", "/desktop/api/organization", 200, _headers(OWNER),
            origin="http://localhost",
        )
        ai_cap = {"disabled_features": [], "result_limit": 5, "viewer_questions": True}
        published = org_client.post(
            "/desktop/api/organization/policy", headers=_headers(OWNER),
            json={
                "enabled": True,
                "revision": current["policy"]["revision"],
                "rules": {"admin": open_rule, "contributor": open_rule},
                "ai": ai_cap,
            },
        )
        assert published.status_code == 200, published.get_data(as_text=True)
        accepted = _request(
            operator, "POST", "/api/team/organization-policy/accept", 200, auth,
            json={"revision": published.json["policy"]["revision"]},
        )
        assert accepted["decision"] == "accepted"
        baseline = _request(
            contributor, "PUT", f"/api/library/work/{work}/privacy", 200, SESSION,
            json={"visibility": "public", "embed": "disabled"},
        )
        assert baseline["visibility"] == "public"

        with closing(sqlite3.connect(organization_database)) as con, con:
            con.execute("UPDATE organization_policy SET rules='{broken' WHERE enabled=1")
        with closing(sqlite3.connect(organization_database)) as con:
            con.row_factory = sqlite3.Row
            with pytest.raises(PolicyIntegrityError):
                organization.sharing_policy(home, workspace["id"])
        _request(org_client, "GET", "/desktop/api/organization", 503, _headers(OWNER),
                 origin="http://localhost")
        _request(operator, "GET", "/api/team/organization-policy", 503, auth)
        denied = _request(
            contributor, "PUT", f"/api/library/work/{work}/privacy", 403, SESSION,
            json={"visibility": "unlisted", "embed": "disabled"},
        )
        assert "This video’s sharing is managed by your workspace administrators." in denied.get_data(as_text=True)
        with closing(sqlite3.connect(station_database)) as con:
            con.row_factory = sqlite3.Row
            assert team_ai_policy.restriction(con, "caption", None, check_capacity=False)

        valid_policy = json.dumps(dict(
            rules={"admin": open_rule, "contributor": open_rule}, scopes={}, ai=ai_cap,
        ))
        with closing(sqlite3.connect(organization_database)) as con, con:
            con.execute("UPDATE organization_policy SET rules=? WHERE enabled=1", (valid_policy,))
        recovered = _request(
            contributor, "PUT", f"/api/library/work/{work}/privacy", 200, SESSION,
            json={"visibility": "unlisted", "embed": "disabled"},
        )
        assert recovered["visibility"] == "unlisted"

        invalid_ai = json.dumps(dict(
            rules={"admin": open_rule, "contributor": open_rule}, scopes={},
            ai={"disabled_features": [], "result_limit": "bad", "viewer_questions": True},
        ))
        with closing(sqlite3.connect(organization_database)) as con, con:
            con.execute("UPDATE organization_policy SET rules=? WHERE enabled=1", (invalid_ai,))
        with closing(sqlite3.connect(organization_database)) as con:
            con.row_factory = sqlite3.Row
            with pytest.raises(PolicyIntegrityError):
                organization.sharing_policy(home, workspace["id"])
        _request(operator, "GET", "/api/team/ai", 503, auth)
        with closing(sqlite3.connect(station_database)) as con:
            con.row_factory = sqlite3.Row
            assert team_ai_policy.viewer_questions(con) is False
            assert team_ai_policy.restriction(con, "caption", None, check_capacity=False)

        invalid_scopes = json.dumps(dict(
            rules={"admin": open_rule, "contributor": open_rule},
            scopes={"not/a/folder/path": {"contributor": _rule(["private"])}}, ai={},
        ))
        with closing(sqlite3.connect(organization_database)) as con, con:
            con.execute("UPDATE organization_policy SET rules=? WHERE enabled=1", (invalid_scopes,))
        with closing(sqlite3.connect(organization_database)) as con:
            con.row_factory = sqlite3.Row
            with pytest.raises(PolicyIntegrityError):
                organization.sharing_policy(home, workspace["id"])
        _request(operator, "GET", "/api/team/ai", 503, auth)
        denied_scopes = _request(
            contributor, "PUT", f"/api/library/work/{work}/privacy", 403, SESSION,
            json={"visibility": "unlisted", "embed": "disabled"},
        )
        assert "This video’s sharing is managed by your workspace administrators." in denied_scopes.get_data(as_text=True)

        with closing(sqlite3.connect(organization_database)) as con, con:
            con.execute(
                "ALTER TABLE organization_policy RENAME TO organization_policy_unavailable"
            )
        try:
            with closing(sqlite3.connect(organization_database)) as con:
                con.row_factory = sqlite3.Row
                with pytest.raises(PolicyIntegrityError):
                    organization.sharing_policy(home, workspace["id"])
        finally:
            with closing(sqlite3.connect(organization_database)) as con, con:
                con.execute(
                    "ALTER TABLE organization_policy_unavailable RENAME TO organization_policy"
                )


def test_sharing_withdrawal_respects_governing_role_and_base_rules(tmp_path, monkeypatch):
    home, workspace, org_client, app, operator, auth, collection = _setup(tmp_path, monkeypatch)
    fixture = tmp_path / "withdrawal.mp4"
    make_fixture(fixture)
    with ExitStack() as cleanup:
        _close(app, cleanup)
        contributor, contributor_record = _member(app, operator, auth, "Withdrawal Contributor", "contributor")
        plus, plus_record = _member(app, operator, auth, "Withdrawal Plus", "contributor_plus")
        admin, _ = _member(app, operator, auth, "Withdrawal Admin", "admin")
        root = _folder(operator, auth, "Withdrawal root")
        outside = _folder(operator, auth, "Withdrawal outside")
        open_rule = _open_rule()
        _set_policy(
            operator, auth,
            {"admin": open_rule, "contributor": open_rule, "contributor_plus": open_rule},
        )

        ungranted = _upload_operator(operator, auth, fixture, "Ungranted public")
        admin_governed = _upload_operator(operator, auth, fixture, "Admin public")
        contributor_governed = _upload_operator(operator, auth, fixture, "Contributor public")
        plus_governed = _upload_operator(operator, auth, fixture, "Plus public")
        _place(operator, auth, [ungranted, admin_governed, contributor_governed, plus_governed], root)
        _work_grant(
            operator, auth, contributor_record["id"], admin_governed,
            {"permission": "view", "capabilities": ["publish"]},
        )
        _work_grant(
            operator, auth, contributor_record["id"], contributor_governed,
            {"permission": "view", "capabilities": ["publish"]},
        )
        _work_grant(
            operator, auth, plus_record["id"], plus_governed,
            {"permission": "view", "capabilities": ["publish"]},
        )
        _request(operator, "PUT", f"/api/library/work/{ungranted}/privacy", 200, auth,
                 json={"visibility": "public", "embed": "anywhere"})
        _request(admin, "PUT", f"/api/library/work/{admin_governed}/privacy", 200, SESSION,
                 json={"visibility": "public", "embed": "anywhere"})
        _request(contributor, "PUT", f"/api/library/work/{contributor_governed}/privacy", 200, SESSION,
                 json={"visibility": "public", "embed": "anywhere"})
        _request(plus, "PUT", f"/api/library/work/{plus_governed}/privacy", 200, SESSION,
                 json={"visibility": "public", "embed": "anywhere"})

        scopes = {
            root: {
                "contributor": _rule(["private", "unlisted"]),
                "contributor_plus": open_rule,
            },
        }
        narrowed = _set_policy(
            operator, auth,
            {"admin": open_rule, "contributor": open_rule, "contributor_plus": open_rule},
            scopes=scopes,
        )
        assert narrowed["withdrawn"] == 1
        for uid in (ungranted, admin_governed, plus_governed):
            assert _request(operator, "GET", f"/api/library/work/{uid}/privacy", headers=auth)["visibility"] == "public"
        assert _request(operator, "GET", f"/api/library/work/{contributor_governed}/privacy", headers=auth)["visibility"] == "private"

        _set_policy(
            operator, auth,
            {"admin": open_rule, "contributor": open_rule, "contributor_plus": open_rule},
            scopes={},
        )
        contributor_base = _upload_operator(operator, auth, fixture, "Base contributor")
        admin_base = _upload_operator(operator, auth, fixture, "Base admin")
        plus_base = _upload_operator(operator, auth, fixture, "Base plus")
        _place(operator, auth, [contributor_base, admin_base, plus_base], outside)
        _work_grant(
            operator, auth, contributor_record["id"], contributor_base,
            {"permission": "view", "capabilities": ["publish"]},
        )
        _work_grant(
            operator, auth, contributor_record["id"], admin_base,
            {"permission": "view", "capabilities": ["publish"]},
        )
        _work_grant(
            operator, auth, plus_record["id"], plus_base,
            {"permission": "view", "capabilities": ["publish"]},
        )
        _request(contributor, "PUT", f"/api/library/work/{contributor_base}/privacy", 200, SESSION,
                 json={"visibility": "public", "embed": "anywhere"})
        _request(admin, "PUT", f"/api/library/work/{admin_base}/privacy", 200, SESSION,
                 json={"visibility": "public", "embed": "anywhere"})
        _request(plus, "PUT", f"/api/library/work/{plus_base}/privacy", 200, SESSION,
                 json={"visibility": "public", "embed": "anywhere"})
        with closing(sqlite3.connect(tmp_path / "station.sqlite")) as con:
            con.execute("UPDATE library_privacy SET policy_role=NULL WHERE work IN (?,?,?)",
                        (contributor_base, admin_base, plus_base))
            con.commit()

        base_narrowed = _set_policy(
            operator, auth,
            {
                "admin": open_rule,
                "contributor": _rule(["private", "unlisted"]),
                "contributor_plus": open_rule,
            },
        )
        assert base_narrowed["withdrawn"] == 1
        assert _request(operator, "GET", f"/api/library/work/{contributor_base}/privacy", headers=auth)["visibility"] == "private"
        for uid in (admin_base, plus_base):
            assert _request(operator, "GET", f"/api/library/work/{uid}/privacy", headers=auth)["visibility"] == "public"


def test_timeline_references_require_media_access(tmp_path, monkeypatch):
    home, workspace, org_client, app, operator, auth, collection = _setup(tmp_path, monkeypatch)
    video = tmp_path / "timeline.mp4"
    audio = tmp_path / "music.wav"
    image = tmp_path / "sticker.png"
    make_fixture(video)
    subprocess.run(
        ["ffmpeg", "-nostdin", "-v", "error", "-f", "lavfi", "-i", "sine=frequency=440:duration=1", str(audio)],
        check=True, timeout=30,
    )
    Image.new("RGB", (64, 64), (20, 40, 60)).save(image)
    with ExitStack() as cleanup:
        _close(app, cleanup)
        plus, plus_record = _member(app, operator, auth, "Timeline Plus", "contributor_plus")

        def upload(path, filename):
            with path.open("rb") as stream:
                response = operator.post(
                    "/api/library/uploads", base_url=ORIGIN, headers=auth,
                    data={"file": (stream, filename), "upload_id": str(uuid4())},
                )
            assert response.status_code == 201, response.get_data(as_text=True)
            return response.json["id"]

        target = upload(video, "Timeline target.mp4")
        clip = upload(video, "Timeline unshared clip.mp4")
        music = upload(audio, "Timeline unshared music.wav")
        sticker = upload(image, "Timeline unshared sticker.png")
        shared_folder = _folder(operator, auth, "Timeline shared references")
        _work_grant(
            operator, auth, plus_record["id"], target,
            {"permission": "view", "capabilities": ["media"]},
        )
        draft = _request(plus, "GET", f"/api/library/work/{target}/timeline", headers=SESSION)
        target_clip = {"work": target, "cut": _version(collection, target), "start": 0, "end": 500}

        def save(settings, status=200):
            return _request(
                plus, "PUT", f"/api/library/work/{target}/timeline", status, SESSION,
                json={"revision": draft["revision"], "base": draft["current"], "settings": settings},
            )

        save({
            "ratio": "16:9", "color": "182629",
            "clips": [{"work": clip, "cut": "0" * 64, "start": 0, "end": 500}],
            "music": None, "brand": None,
        }, 404)
        save({
            "ratio": "16:9", "color": "182629",
            "clips": [dict(target_clip, sticker={
                "work": sticker, "cut": _version(collection, sticker), "position": "center", "size": 30,
            })],
            "music": None, "brand": None,
        }, 404)
        save({
            "ratio": "16:9", "color": "182629",
            "clips": [dict(target_clip, sticker={
                "work": clip, "cut": _version(collection, clip), "position": "center", "size": 30,
            })],
            "music": None, "brand": None,
        }, 404)
        save({
            "ratio": "16:9", "color": "182629",
            "clips": [target_clip],
            "music": {"work": music, "start": 0, "gain": 50}, "brand": None,
        }, 404)
        sticker_preview = {
            "ratio": "16:9",
            "sticker": {"work": sticker, "cut": "0" * 64, "position": "center", "size": 30},
        }
        _request(plus, "POST", "/api/library/timeline-stickers/preview", 404, SESSION, json=sticker_preview)
        sticker_preview["sticker"] = {"work": sticker, "cut": _version(collection, sticker),
                                      "position": "center", "size": 30}
        _request(plus, "POST", "/api/library/timeline-stickers/preview", 404, SESSION, json=sticker_preview)

        _place(operator, auth, [clip, music, sticker], shared_folder)
        _request(
            operator, "PUT", f"/api/team/members/{plus_record['id']}/folders/{shared_folder}", 204, auth,
            json={"permission": "view", "capabilities": ["media"]},
        )
        saved = save({
            "ratio": "16:9", "color": "182629",
            "clips": [
                target_clip,
                {
                    "work": clip, "cut": _version(collection, clip), "start": 0, "end": 500,
                    "sticker": {
                        "work": sticker, "cut": _version(collection, sticker),
                        "position": "center", "size": 30,
                    },
                },
            ],
            "music": {"work": music, "start": 0, "gain": 50}, "brand": None,
        })
        assert saved["settings"]["clips"][1]["sticker"]["work"] == sticker
        preview = plus.post(
            "/api/library/timeline-stickers/preview", base_url=ORIGIN, headers=SESSION,
            json=sticker_preview,
        )
        assert preview.status_code == 200, preview.get_data(as_text=True)
        assert preview.mimetype == "image/png"


def test_timeline_worker_reauthorizes_references_before_load_and_commit(tmp_path, monkeypatch):
    deferred = _defer_timeline_editor(monkeypatch)
    home, workspace, org_client, app, operator, auth, collection = _setup(tmp_path, monkeypatch)
    video = tmp_path / "worker.mp4"
    audio = tmp_path / "worker.wav"
    image = tmp_path / "worker.png"
    make_fixture(video)
    subprocess.run(
        ["ffmpeg", "-nostdin", "-v", "error", "-f", "lavfi", "-i", "sine=frequency=440:duration=1", str(audio)],
        check=True, timeout=30,
    )
    Image.new("RGB", (64, 64), (20, 40, 60)).save(image)
    database = tmp_path / "station.sqlite"
    with ExitStack() as cleanup:
        _close(app, cleanup)
        assert len(deferred) == 1
        load_admin, load_admin_record = _member(app, operator, auth, "Render Load Admin", "admin")
        commit_admin, commit_admin_record = _member(app, operator, auth, "Render Commit Admin", "admin")

        def upload(path, filename):
            with path.open("rb") as stream:
                response = operator.post(
                    "/api/library/uploads", base_url=ORIGIN, headers=auth,
                    data={"file": (stream, filename), "upload_id": str(uuid4())},
                )
            assert response.status_code == 201, response.get_data(as_text=True)
            return response.json["id"]

        target = upload(video, "Render target.mp4")
        clip = upload(video, "Render clip.mp4")
        music = upload(audio, "Render music.wav")
        sticker = upload(image, "Render sticker.png")
        settings = {
            "ratio": "16:9", "color": "182629",
            "clips": [
                {"work": target, "cut": _version(collection, target), "start": 0, "end": 500},
                {
                    "work": clip, "cut": _version(collection, clip), "start": 0, "end": 500,
                    "sticker": {
                        "work": sticker, "cut": _version(collection, sticker),
                        "position": "center", "size": 30,
                    },
                },
            ],
            "music": {"work": music, "start": 0, "gain": 50}, "brand": None,
        }

        def queue_render(client):
            draft = _request(client, "GET", f"/api/library/work/{target}/timeline", headers=SESSION)
            saved = _request(
                client, "PUT", f"/api/library/work/{target}/timeline", 200, SESSION,
                json={"revision": draft["revision"], "base": draft["current"], "settings": settings},
            )
            return _request(
                client, "POST", f"/api/library/work/{target}/timeline/render", 202, SESSION,
                json={"revision": saved["revision"]},
            )["id"]

        def wait_job(job_id):
            deadline = time.time() + 20
            while time.time() < deadline:
                with closing(sqlite3.connect(database)) as con:
                    row = con.execute(
                        "SELECT state,result,error FROM video_editor_job WHERE id=?", (job_id,),
                    ).fetchone()
                if row and row[0] in ("failed", "saved"):
                    return row
                time.sleep(0.05)
            raise AssertionError("Timeline render did not finish.")

        before = _version(collection, target)
        load_job = queue_render(load_admin)
        _request(
            operator, "PUT", f"/api/team/members/{load_admin_record['id']}", 204, auth,
            json={"role": "contributor"},
        )
        _work_grant(
            operator, auth, load_admin_record["id"], target,
            {"permission": "view", "capabilities": ["media"]},
        )
        deferred[0].run()
        state, result, error = wait_job(load_job)
        assert state == "failed" and result is None
        assert "not found" in (error or "").lower()
        assert _version(collection, target) == before

        import timeline_jobs
        original_render = timeline_jobs.render

        def render_then_revoke(*args, **kwargs):
            rendered = original_render(*args, **kwargs)
            with closing(sqlite3.connect(database)) as con:
                con.execute("PRAGMA busy_timeout=30000")
                con.execute("UPDATE team_member SET role='contributor' WHERE id=?",
                            (commit_admin_record["id"],))
                con.execute(
                    """INSERT OR REPLACE INTO team_work_grant(member,work,permission,can_comment,capabilities)
                       VALUES(?,?,?,?,?)""",
                    (commit_admin_record["id"], target, "view", 0, json.dumps(["media"])),
                )
                con.commit()
            return rendered

        monkeypatch.setattr(timeline_jobs, "render", render_then_revoke)
        commit_job = queue_render(commit_admin)
        state, result, error = wait_job(commit_job)
        assert state == "failed" and result is None
        assert "not found" in (error or "").lower()
        assert _version(collection, target) == before


def _workspace_app(home, directory, operator, name, *, organization_policy=None):
    (directory / "collection" / "objects").mkdir(parents=True, exist_ok=True)
    dump(
        directory / "collection" / "manifest.json",
        {"schema": 1, "institution": name, "works": []},
    )
    app = create_app(directory / "collection", directory / "institution.sqlite", operator, name,
                     organization_policy=organization_policy)
    organization.register_claim(app, home, lambda secure: None, directory)
    return app


def _desktop_owner(home, operator):
    return _app(home, operator).test_client()


def _invite_and_claim(home, client):
    invited = client.post(
        "/desktop/api/organization/members", headers=_headers(OWNER), json={"name": "Sam"},
    )
    assert invited.status_code == 201, invited.get_data(as_text=True)
    token = invited.json["path"].split("#", 1)[1]
    claimed = _desktop_owner(home, OWNER).post(
        "/api/organization/join",
        json={
            "token": token,
            "name": "Sam",
            "login": "sam",
            "password": "Organization member fixture password",
        },
    )
    assert claimed.status_code == 200, claimed.get_data(as_text=True)
    return invited.json["member"]["id"]


def _organization_cookie(home, login="sam"):
    response = _desktop_owner(home, OWNER).post(
        "/api/organization/session",
        headers={"X-CuePorch-Organization": "1"},
        json={"login": login, "password": "Organization member fixture password"},
    )
    assert response.status_code == 200, response.get_data(as_text=True)
    return response.headers["Set-Cookie"].split(";", 1)[0].split("=", 1)[1]


def _invite_team(client, operator, email, role):
    response = client.post(
        "/api/team/invitations",
        headers={"Authorization": "Bearer " + operator, "X-CuePorch-Team": "1"},
        json={"email": email, "role": role, "send_email": False},
    )
    assert response.status_code == 201, response.get_data(as_text=True)
    return response.json


def _join_team(client, token, name):
    response = client.post(
        "/api/team/join",
        headers={"X-CuePorch-Team": "1"},
        json={"invitation": token, "name": name, "password": PASSWORD},
    )
    assert response.status_code == 201, response.get_data(as_text=True)
    return response.json


def _make_child_owner(client, operator, email):
    invited = _invite_team(client, operator, email, "admin")
    joined = _join_team(client, invited["path"].split("#", 1)[1], "Workspace Owner")
    response = client.put(
        "/api/team/owner/" + joined["id"],
        headers={"Authorization": "Bearer " + operator, "X-CuePorch-Team": "1"},
        json={"previous": None},
    )
    assert response.status_code == 204, response.get_data(as_text=True)
    return joined


def _make_child_viewer(client, operator, email, name="Sam"):
    invited = _invite_team(client, operator, email, "viewer")
    return _join_team(client, invited["path"].split("#", 1)[1], name)


def _enroll_child(home, directory, operator):
    response = _desktop_owner(directory, operator).post(
        "/desktop/api/organization/workspaces", headers=_headers(operator),
    )
    assert response.status_code == 200, response.get_data(as_text=True)


def _link_child_member(member, owner, member_id):
    status = member.get("/api/team/organization-link")
    assert status.status_code == 200, status.get_data(as_text=True)
    data = status.json
    assert data["member"]["id"] == member_id
    assert data["workspace"]["enrolled"] is True
    proposed = member.post(
        "/api/team/organization-link",
        headers={"X-CuePorch-Team": "1"},
        json={"revision": data["workspace"]["revision"], "confirm": True},
    )
    assert proposed.status_code == 201, proposed.get_data(as_text=True)
    link = proposed.json["link"]
    approved = owner.post(
        "/api/team/organization-links/" + link["id"] + "/approve",
        headers={"X-CuePorch-Team": "1"},
        json={"revision": link["revision"], "confirm": True},
    )
    assert approved.status_code == 200, approved.get_data(as_text=True)
    assert approved.json["link"]["state"] == "active"
    return link


def _org_member(payload, member_id):
    return next(item for item in payload["members"] if item["id"] == member_id)


def _workspace_events(directory):
    with closing(sqlite3.connect(directory / "institution.sqlite")) as con:
        con.row_factory = sqlite3.Row
        return [dict(row) for row in con.execute(
            "SELECT actor,action,subject,detail FROM team_membership_event ORDER BY sequence"
        )]


def _workspace_suspension(directory, account_id):
    with closing(sqlite3.connect(directory / "institution.sqlite")) as con:
        con.row_factory = sqlite3.Row
        row = con.execute(
            "SELECT reason FROM team_member_suspension WHERE member=?", (account_id,),
        ).fetchone()
        return row["reason"] if row else None


def _workspace_account_row(directory, account_id):
    with closing(sqlite3.connect(directory / "institution.sqlite")) as con:
        con.row_factory = sqlite3.Row
        return con.execute(
            "SELECT id,role,removed,password_hash FROM team_member WHERE id=?", (account_id,),
        ).fetchone()


def _linked_child_workspace(home, name, owner_key, *, owner_email, member_email,
                            member_id, org_cookie):
    directory = home / "workspaces" / uuid4().hex
    identity = _workspace(directory, name, owner_key)
    _enroll_child(home, directory, owner_key)
    app = _workspace_app(home, directory, owner_key, name)
    owner = app.test_client()
    _make_child_owner(owner, owner_key, owner_email)
    member = app.test_client()
    account = _make_child_viewer(member, owner_key, member_email)
    member.set_cookie("cueporch-org", org_cookie)
    _link_child_member(member, owner, member_id)
    return SimpleNamespace(directory=directory, identity=identity, app=app,
                           owner_key=owner_key, owner=owner, member=member, account=account)


def _organization_fixture(tmp_path, monkeypatch):
    monkeypatch.delenv("CUEPORCH_PUBLIC_URL", raising=False)
    monkeypatch.setattr("institution.library_worker.start", lambda *_: None)
    home = tmp_path / "primary"
    _workspace(home, "Primary station", OWNER)
    org_client = _desktop_owner(home, OWNER)
    created = org_client.post(
        "/desktop/api/organization", headers=_headers(OWNER), json={"name": "Governance org"},
    )
    assert created.status_code == 201, created.get_data(as_text=True)
    member_id = _invite_and_claim(home, org_client)
    org_cookie = _organization_cookie(home)
    return home, org_client, member_id, org_cookie


def _seed_member_cleanup_state(directory, account_id, *, suspended=True):
    database = directory / "institution.sqlite"
    folder = "cleanup-folder-" + account_id
    group = "cleanup-group-" + account_id
    work = "cleanup-work-" + account_id
    token_hash = "cleanup-token-" + account_id
    subject = "cleanup-subject-" + account_id
    publication = "cleanup-publication-" + account_id
    other = "other-" + account_id
    with closing(sqlite3.connect(database)) as con, con:
        con.execute("INSERT INTO library_folder(id,parent,name,color) VALUES(?,NULL,?,?)",
                    (folder, "Cleanup folder", "#123456"))
        con.execute("INSERT INTO team_group(id,name,revision) VALUES(?,?,?)",
                    (group, "Cleanup group " + account_id, "group-revision"))
        con.execute("INSERT INTO team_group_member(team_group,member) VALUES(?,?)", (group, account_id))
        con.execute("INSERT INTO team_member_role_override(member) VALUES(?)", (account_id,))
        if suspended:
            con.execute("INSERT INTO team_member_suspension(member,reason,at) VALUES(?,?,?)",
                        (account_id, "manual", 1.0))
        con.execute(
            "INSERT INTO team_folder_grant(member,folder,permission,can_comment,capabilities,can_manage) "
            "VALUES(?,?,?,?,?,?)",
            (account_id, folder, "edit", 1, '["comment","details"]', 0),
        )
        con.execute(
            "INSERT INTO team_work_grant(member,work,permission,can_comment,capabilities) "
            "VALUES(?,?,?,?,?)",
            (account_id, work, "edit", 1, '["comment"]'),
        )
        con.execute(
            "INSERT INTO account_authenticator(scope,account,seed,last_step) VALUES('team',?,?,1)",
            (account_id, b"seed"),
        )
        con.execute(
            "INSERT INTO account_authenticator(scope,account,seed,last_step) VALUES('team',?,?,1)",
            (other, b"seed"),
        )
        con.execute("INSERT INTO account_recovery_code(scope,account,code_hash) VALUES('team',?,?)",
                    (account_id, b"recovery"))
        con.execute("INSERT INTO account_email_factor(scope,account) VALUES('team',?)", (account_id,))
        con.execute(
            """INSERT INTO account_email_factor_challenge
               (scope,account,address,revision,purpose,password_version,proof,created,expires,delivered)
               VALUES('team',?,?,?,?,?,?,?,?,?)""",
            (account_id, "sam@example.test", "factor-revision", "sign_in", "v1",
             b"proof", 1.0, 9999999999.0, 1),
        )
        for scope in ("team", "team-address-change"):
            con.execute(
                "INSERT INTO account_verified_email(scope,account,address,verified) VALUES(?,?,?,?)",
                (scope, account_id, "sam@example.test", 1.0),
            )
            con.execute(
                """INSERT INTO account_email_verification
                   (scope,account,address,revision,code_hash,created,expires,delivered)
                   VALUES(?,?,?,?,?,?,?,?)""",
                (scope, account_id, "new@example.test", "verification-" + scope,
                 b"code", 1.0, 9999999999.0, 1),
            )
            con.execute(
                """INSERT INTO account_password_reset
                   (scope,account,address,token_hash,password_version,created,expires,delivered)
                   VALUES(?,?,?,?,?,?,?,?)""",
                (scope, account_id, "new@example.test", "reset-" + scope,
                 "v1", 1.0, 9999999999.0, 1),
            )
            con.execute(
                "INSERT INTO account_notice_preference(scope,account,kind,address) VALUES(?,?,?,?)",
                (scope, account_id, "security", "sam@example.test"),
            )
            con.execute(
                """INSERT INTO account_notice
                   (scope,account,kind,event,resource,created,state,attempts,next_attempt)
                   VALUES(?,?,?,?,?,?,?,?,?)""",
                (scope, account_id, "security", "cleanup-" + scope, "resource-1",
                 1.0, "queued", 0, 0.0),
            )
        con.execute(
            "INSERT INTO team_session(token_hash,member,expires,last_active) VALUES(?,?,?,?)",
            ("session-" + account_id, account_id, 9999999999.0, 0.0),
        )
        con.execute(
            "INSERT INTO team_session(token_hash,member,expires,last_active) VALUES(?,?,?,?)",
            (token_hash, account_id, 9999999999.0, 0.0),
        )
        for provider in ("facebook:" + account_id, "facebook:other-" + account_id):
            con.execute(
                """INSERT INTO workspace_integration_attempt
                   (provider,state,binding,verifier,redirect_uri,expires,claimed,context)
                   VALUES(?,?,?,?,?,?,?,?)""",
                (provider, "pending", "binding", "verifier", "https://example.test/callback",
                 9999999999, 0, "{}"),
            )
            con.execute(
                "INSERT INTO workspace_integration_connection(provider,revision,token) VALUES(?,?,?)",
                (provider, "connection-revision", b"token"),
            )
        con.execute(
            """INSERT INTO social_publication
               (id,provider,connection,actor,work,cut,sha256,bytes,media_type,metadata,
                state,due,session,connection_owner)
               VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (publication, "facebook", "facebook:" + account_id, "team:" + account_id, work,
             "cut-1", "0" * 64, 10, "video/mp4", "{}", "queued", 0, b"session", account_id),
        )
        con.execute(
            "INSERT INTO action(id,step,payload,status,decision,actor,created) VALUES(?,?,?,?,?,?,?)",
            (publication, "publish", "{}", "waiting", None, "team:" + account_id, 1.0),
        )
        con.execute(
            """INSERT INTO video_editor_job(id,work,actor,revision,base,contents,state,result,error)
               VALUES(?,?,?,?,?,?,?,?,?)""",
            ("job-" + account_id, work, "team:" + account_id, "job-revision", "base",
             "{}", "rendering", None, None),
        )
        con.execute("INSERT INTO team_saml_identity(issuer,subject,member) VALUES(?,?,?)",
                    ("https://idp.test", subject, account_id))
        con.execute("INSERT INTO team_saml_session(token_hash,subject,session_index) VALUES(?,?,?)",
                    (token_hash, subject, "session-index"))
        con.execute(
            """INSERT INTO team_saml_private_mode(state,member,session,enabled,impact,started)
               VALUES(?,?,?,?,?,?)""",
            ("private-" + account_id, account_id, "saml-session", 1, "{}", 1.0),
        )
        con.execute(
            """INSERT INTO team_scim_user
               (member,issuer,external_id,given_name,family_name,locale,created,modified,deleted)
               VALUES(?,?,?,?,?,?,?,?,0)""",
            (account_id, "https://idp.test", "external-" + account_id, "Sam", "Member",
             "en-US", 1.0, 1.0),
        )


def _assert_member_cleanup(directory, account_id):
    database = directory / "institution.sqlite"
    publication = "cleanup-publication-" + account_id
    scoped = (
        ("account_authenticator", ("team",)),
        ("account_recovery_code", ("team",)),
        ("account_email_factor", ("team",)),
        ("account_email_factor_challenge", ("team",)),
        ("account_verified_email", ("team", "team-address-change")),
        ("account_email_verification", ("team", "team-address-change")),
        ("account_password_reset", ("team", "team-address-change")),
        ("account_notice_preference", ("team", "team-address-change")),
        ("account_notice", ("team", "team-address-change")),
    )
    with closing(sqlite3.connect(database)) as con:
        con.row_factory = sqlite3.Row
        member = con.execute(
            "SELECT removed,password_hash FROM team_member WHERE id=?", (account_id,),
        ).fetchone()
        assert member["removed"] is not None and member["password_hash"] == ""
        for table, scopes in scoped:
            for scope in scopes:
                assert con.execute(
                    f"SELECT count(*) FROM {table} WHERE scope=? AND account=?",
                    (scope, account_id),
                ).fetchone()[0] == 0
        for table, column in (
            ("team_session", "member"),
            ("team_work_grant", "member"),
            ("team_folder_grant", "member"),
            ("team_group_member", "member"),
            ("team_member_role_override", "member"),
            ("team_member_suspension", "member"),
            ("team_saml_identity", "member"),
            ("team_saml_private_mode", "member"),
        ):
            assert con.execute(
                f"SELECT count(*) FROM {table} WHERE {column}=?", (account_id,),
            ).fetchone()[0] == 0
        assert con.execute(
            "SELECT count(*) FROM team_saml_session WHERE subject=? OR token_hash=?",
            ("cleanup-subject-" + account_id, "cleanup-token-" + account_id),
        ).fetchone()[0] == 0
        for table in ("workspace_integration_attempt", "workspace_integration_connection"):
            assert con.execute(
                f"SELECT count(*) FROM {table} WHERE provider=?", ("facebook:" + account_id,),
            ).fetchone()[0] == 0
            assert con.execute(
                f"SELECT count(*) FROM {table} WHERE provider=?",
                ("facebook:other-" + account_id,),
            ).fetchone()[0] == 1
        publication_row = con.execute(
            "SELECT state,session,error FROM social_publication WHERE id=?", (publication,),
        ).fetchone()
        assert publication_row["state"] == "canceled" and publication_row["session"] is None
        assert publication_row["error"]
        action_row = con.execute(
            "SELECT status,decision FROM action WHERE id=?", (publication,),
        ).fetchone()
        assert (action_row["status"], action_row["decision"]) == ("canceled", "disconnect")
        job_row = con.execute(
            "SELECT state,error FROM video_editor_job WHERE id=?", ("job-" + account_id,),
        ).fetchone()
        assert job_row["state"] == "failed" and job_row["error"]
        scim_row = con.execute(
            "SELECT deleted FROM team_scim_user WHERE member=?", (account_id,),
        ).fetchone()
        assert scim_row["deleted"] == 1
        assert con.execute(
            "SELECT count(*) FROM account_authenticator WHERE account=?", ("other-" + account_id,),
        ).fetchone()[0] == 1


def test_organization_propagates_membership_and_roles_across_workspaces(tmp_path, monkeypatch):
    monkeypatch.delenv("CUEPORCH_PUBLIC_URL", raising=False)
    monkeypatch.setattr("institution.library_worker.start", lambda *_: None)
    home = tmp_path / "primary"
    primary = _workspace(home, "Primary station", OWNER)
    org_client = _desktop_owner(home, OWNER)
    created = org_client.post(
        "/desktop/api/organization", headers=_headers(OWNER), json={"name": "North Shore"},
    )
    assert created.status_code == 201, created.get_data(as_text=True)
    member_id = _invite_and_claim(home, org_client)
    org_cookie = _organization_cookie(home)

    child_a = home / "workspaces" / uuid4().hex
    child_b = home / "workspaces" / uuid4().hex
    owner_a_key = "child-a-owner-governance-matrix-000"
    owner_b_key = "child-b-owner-governance-matrix-000"
    _workspace(child_a, "Studio", owner_a_key)
    _workspace(child_b, "Annex", owner_b_key)
    _enroll_child(home, child_a, owner_a_key)
    _enroll_child(home, child_b, owner_b_key)
    app_a = _workspace_app(home, child_a, owner_a_key, "Studio")
    app_b = _workspace_app(home, child_b, owner_b_key, "Annex")

    with ExitStack() as cleanup:
        _close(app_a, cleanup)
        _close(app_b, cleanup)
        owner_a = app_a.test_client()
        _make_child_owner(owner_a, owner_a_key, "owner-a@example.test")
        owner_b = app_b.test_client()
        _make_child_owner(owner_b, owner_b_key, "owner-b@example.test")
        member_a = app_a.test_client()
        account_a = _make_child_viewer(member_a, owner_a_key, "sam@example.test")
        member_a.set_cookie("cueporch-org", org_cookie)
        member_b = app_b.test_client()
        account_b = _make_child_viewer(member_b, owner_b_key, "sam@example.test")
        member_b.set_cookie("cueporch-org", org_cookie)
        _link_child_member(member_a, owner_a, member_id)
        _link_child_member(member_b, owner_b, member_id)

        payload = _request(org_client, "GET", "/desktop/api/organization", 200,
                           _headers(OWNER), origin="http://localhost")
        accounts = {item["workspace"]: item for item in payload["workspace_accounts"]}
        assert len(accounts) == 2
        workspace_by_name = {item["name"]: item["workspace"] for item in payload["workspaces"]}
        studio_id = workspace_by_name["Studio"]
        annex_id = workspace_by_name["Annex"]
        assert set(accounts) == {studio_id, annex_id}
        assert all(item["member"] == member_id for item in payload["workspace_accounts"])
        assert accounts[studio_id]["account"] == account_a["id"]
        assert accounts[annex_id]["account"] == account_b["id"]
        assert accounts[studio_id]["role"] == "viewer" and accounts[annex_id]["role"] == "viewer"
        assert accounts[studio_id]["available"] is True and accounts[annex_id]["available"] is True
        assert accounts[studio_id]["suspended"] is False and accounts[annex_id]["suspended"] is False

        changed = org_client.post(
            f"/desktop/api/organization/members/{member_id}/workspace-role",
            headers=_headers(OWNER), json={"workspace": studio_id, "role": "contributor"},
        )
        assert changed.status_code == 200, changed.get_data(as_text=True)
        updated = {item["workspace"]: item for item in changed.json["workspace_accounts"]}
        assert updated[studio_id]["role"] == "contributor"
        assert updated[annex_id]["role"] == "viewer"
        account = member_a.get("/api/team/account")
        assert account.status_code == 200, account.get_data(as_text=True)
        assert account.json["role"] == "contributor"
        assert account.json["role_capabilities"] == ROLE_CAPABILITIES["contributor"]
        child_audit = _workspace_events(child_a)
        assert any(event["action"] == "organization_role_changed"
                   and event["detail"] == "viewer -> contributor" for event in child_audit)
        org_events = changed.json["events"]
        assert any(event["action"] == "workspace_role_changed"
                   and event["workspace"] == studio_id
                   and "viewer->contributor" in event["detail"] for event in org_events)

        invalid_role = org_client.post(
            f"/desktop/api/organization/members/{member_id}/workspace-role",
            headers=_headers(OWNER), json={"workspace": studio_id, "role": "owner"},
        )
        assert invalid_role.status_code == 400
        invalid_workspace = org_client.post(
            f"/desktop/api/organization/members/{member_id}/workspace-role",
            headers=_headers(OWNER), json={"workspace": "not-an-id", "role": "viewer"},
        )
        assert invalid_workspace.status_code == 400
        unenrolled = org_client.post(
            f"/desktop/api/organization/members/{member_id}/workspace-role",
            headers=_headers(OWNER), json={"workspace": uuid4().hex, "role": "viewer"},
        )
        assert unenrolled.status_code == 409
        primary_link = org_client.post(
            f"/desktop/api/organization/members/{member_id}/workspace-role",
            headers=_headers(OWNER), json={"workspace": primary["id"], "role": "viewer"},
        )
        assert primary_link.status_code == 409
        assert "before changing its role." in primary_link.get_data(as_text=True)

        with closing(sqlite3.connect(child_b / "institution.sqlite")) as con:
            team_accounts.initialize_permissions(con)
            team_accounts.suspend_account(con, account_b["id"], "manual")
            con.commit()

        invalid_suspend = org_client.post(
            f"/desktop/api/organization/members/{member_id}/suspend",
            headers=_headers(OWNER), json={"propagate": "yes"},
        )
        assert invalid_suspend.status_code == 400
        assert _org_member(
            _request(org_client, "GET", "/desktop/api/organization", 200,
                     _headers(OWNER), origin="http://localhost"),
            member_id,
        )["state"] == "active"

        suspended = org_client.post(
            f"/desktop/api/organization/members/{member_id}/suspend",
            headers=_headers(OWNER), json={"propagate": True},
        )
        assert suspended.status_code == 200, suspended.get_data(as_text=True)
        org_id = suspended.json["organization"]["id"]
        propagation = {item["workspace"]: item for item in suspended.json["propagation"]}
        assert propagation[studio_id]["status"] == "updated"
        assert propagation[annex_id]["status"] == "skipped"
        assert propagation[annex_id]["reason"] == "other_suspension"
        assert _workspace_suspension(child_a, account_a["id"]) == "organization:" + org_id
        assert _workspace_suspension(child_b, account_b["id"]) == "manual"
        assert member_a.get("/api/team/account").status_code == 401
        events = suspended.json["events"]
        assert any(event["action"] == "member_suspended" for event in events)
        assert any(event["action"] == "workspace_member_suspended" and event["workspace"] == studio_id
                   for event in events)
        assert any(event["action"] == "workspace_propagation_skipped"
                   and event["workspace"] == annex_id
                   and event["detail"].endswith(":other_suspension") for event in events)
        assert any(event["action"] == "organization_member_suspended"
                   and event["detail"] == org_id for event in _workspace_events(child_a))

        reactivated = org_client.post(
            f"/desktop/api/organization/members/{member_id}/reactivate",
            headers=_headers(OWNER), json={"propagate": True},
        )
        assert reactivated.status_code == 200, reactivated.get_data(as_text=True)
        propagation = {item["workspace"]: item for item in reactivated.json["propagation"]}
        assert propagation[studio_id]["status"] == "updated"
        assert propagation[annex_id]["status"] == "skipped"
        assert propagation[annex_id]["reason"] == "other_suspension"
        assert _workspace_suspension(child_a, account_a["id"]) is None
        assert _workspace_suspension(child_b, account_b["id"]) == "manual"
        events = reactivated.json["events"]
        assert any(event["action"] == "member_reactivated" for event in events)
        assert any(event["action"] == "workspace_member_reactivated" and event["workspace"] == studio_id
                   for event in events)
        assert any(event["action"] == "workspace_propagation_skipped"
                   and event["workspace"] == annex_id
                   and event["detail"].endswith(":other_suspension") for event in events)
        assert any(event["action"] == "organization_member_reactivated" for event in _workspace_events(child_a))
        signed_in = member_a.post(
            "/api/team/session", headers={"X-CuePorch-Team": "1"},
            json={"email": "sam@example.test", "password": PASSWORD},
        )
        assert signed_in.status_code == 200, signed_in.get_data(as_text=True)
        assert member_a.get("/api/team/account").json["role"] == "contributor"

        removed = org_client.delete(
            f"/desktop/api/organization/members/{member_id}",
            headers=_headers(OWNER), json={"propagate": True},
        )
        assert removed.status_code == 200, removed.get_data(as_text=True)
        propagation = {item["workspace"]: item for item in removed.json["propagation"]}
        assert propagation[studio_id]["status"] == "updated"
        assert propagation[annex_id]["status"] == "updated"
        assert _workspace_account_row(child_a, account_a["id"])["removed"] is not None
        assert _workspace_account_row(child_b, account_b["id"])["removed"] is not None
        assert any(event["action"] == "organization_member_removed" for event in _workspace_events(child_a))
        assert any(event["action"] == "organization_member_removed" for event in _workspace_events(child_b))
        events = removed.json["events"]
        assert any(event["action"] == "member_removed" for event in events)
        assert sum(1 for event in events if event["action"] == "workspace_member_removed") >= 2
        assert removed.json["workspace_accounts"] == []
        assert all(item["id"] != member_id for item in removed.json["members"])
        assert member_a.get("/api/team/account").status_code == 401
        fresh = app_a.test_client()
        refused = fresh.post(
            "/api/team/session", headers={"X-CuePorch-Team": "1"},
            json={"email": "sam@example.test", "password": PASSWORD},
        )
        assert refused.status_code == 401


def test_organization_propagation_persists_partial_outcomes_and_retries(tmp_path, monkeypatch):
    home, org_client, member_id, org_cookie = _organization_fixture(tmp_path, monkeypatch)
    with ExitStack() as cleanup:
        first = _linked_child_workspace(
            home, "First", "first-propagation-owner-governance-000",
            owner_email="first-owner@example.test", member_email="first-member@example.test",
            member_id=member_id, org_cookie=org_cookie,
        )
        second = _linked_child_workspace(
            home, "Second", "second-propagation-owner-governance-000",
            owner_email="second-owner@example.test", member_email="second-member@example.test",
            member_id=member_id, org_cookie=org_cookie,
        )
        _close(first.app, cleanup)
        _close(second.app, cleanup)
        org_id = _request(
            org_client, "GET", "/desktop/api/organization", 200, _headers(OWNER),
            origin="http://localhost",
        )["organization"]["id"]
        with closing(sqlite3.connect(second.directory / "institution.sqlite")) as con, con:
            con.execute(
                """CREATE TRIGGER fail_organization_suspend
                   BEFORE INSERT ON team_member_suspension
                   BEGIN SELECT RAISE(ABORT,'forced propagation failure'); END"""
            )
        suspended = org_client.post(
            f"/desktop/api/organization/members/{member_id}/suspend",
            headers=_headers(OWNER), json={"propagate": True},
        )
        assert suspended.status_code == 200, suspended.get_data(as_text=True)
        results = {item["workspace"]: item for item in suspended.json["propagation"]}
        assert results[first.identity["id"]]["status"] == "updated"
        assert results[second.identity["id"]]["status"] == "failed"
        assert results[second.identity["id"]]["reason"] == "workspace_error"
        assert _workspace_suspension(first.directory, first.account["id"]) == "organization:" + org_id
        assert _workspace_suspension(second.directory, second.account["id"]) is None
        with closing(sqlite3.connect(home / organization.DATABASE)) as con:
            con.row_factory = sqlite3.Row
            intent = con.execute(
                "SELECT id,state FROM organization_propagation ORDER BY created DESC,id DESC LIMIT 1"
            ).fetchone()
            intent_id = intent["id"]
            assert intent["state"] == "partial"
            targets = {
                row["workspace"]: dict(row) for row in con.execute(
                    "SELECT * FROM organization_propagation_target WHERE intent=?", (intent_id,),
                )
            }
            assert targets[first.identity["id"]]["status"] == "updated"
            assert targets[second.identity["id"]]["status"] == "failed"
            assert targets[second.identity["id"]]["retryable"] == 1
            assert all(row["audited_revision"] == row["outcome_revision"] for row in targets.values())

        with closing(sqlite3.connect(second.directory / "institution.sqlite")) as con, con:
            con.execute("DROP TRIGGER fail_organization_suspend")
        _request(
            org_client, "GET", "/desktop/api/organization", 200, _headers(OWNER),
            origin="http://localhost",
        )
        assert _workspace_suspension(second.directory, second.account["id"]) == "organization:" + org_id
        with closing(sqlite3.connect(home / organization.DATABASE)) as con:
            con.row_factory = sqlite3.Row
            assert con.execute(
                "SELECT state FROM organization_propagation WHERE id=?", (intent_id,),
            ).fetchone()["state"] == "completed"
            targets = con.execute(
                "SELECT status,audited_revision,outcome_revision FROM organization_propagation_target "
                "WHERE intent=?", (intent_id,),
            ).fetchall()
            assert all(row["status"] == "updated" and row["audited_revision"] == row["outcome_revision"]
                       for row in targets)
            events = [row["action"] for row in con.execute(
                "SELECT action FROM organization_event WHERE action LIKE 'workspace_%'"
            )]
            assert events.count("workspace_member_suspended") == 2
            assert events.count("workspace_propagation_skipped") == 1
        assert sum(1 for event in _workspace_events(first.directory)
                   if event["action"] == "organization_member_suspended") == 1
        assert sum(1 for event in _workspace_events(second.directory)
                   if event["action"] == "organization_member_suspended") == 1

        _request(
            org_client, "GET", "/desktop/api/organization", 200, _headers(OWNER),
            origin="http://localhost",
        )
        with closing(sqlite3.connect(home / organization.DATABASE)) as con:
            con.row_factory = sqlite3.Row
            events = [row["action"] for row in con.execute(
                "SELECT action FROM organization_event WHERE action LIKE 'workspace_%'"
            )]
            assert events.count("workspace_member_suspended") == 2
            assert events.count("workspace_propagation_skipped") == 1
        assert sum(1 for event in _workspace_events(second.directory)
                   if event["action"] == "organization_member_suspended") == 1


def test_organization_propagation_audit_failure_is_surfaced_and_retried(tmp_path, monkeypatch):
    home, org_client, member_id, org_cookie = _organization_fixture(tmp_path, monkeypatch)
    with ExitStack() as cleanup:
        child = _linked_child_workspace(
            home, "Audit Child", "audit-child-owner-governance-000",
            owner_email="audit-owner@example.test", member_email="audit-member@example.test",
            member_id=member_id, org_cookie=org_cookie,
        )
        _close(child.app, cleanup)
        org_id = _request(
            org_client, "GET", "/desktop/api/organization", 200, _headers(OWNER),
            origin="http://localhost",
        )["organization"]["id"]
        with closing(sqlite3.connect(home / organization.DATABASE)) as con, con:
            con.execute(
                """CREATE TRIGGER fail_organization_propagation_audit
                   BEFORE INSERT ON organization_event
                   WHEN NEW.action LIKE 'workspace_member_%'
                   BEGIN SELECT RAISE(ABORT,'forced propagation audit failure'); END"""
            )
        failed = org_client.post(
            f"/desktop/api/organization/members/{member_id}/suspend",
            headers=_headers(OWNER), json={"propagate": True},
        )
        assert failed.status_code == 503
        assert _workspace_suspension(child.directory, child.account["id"]) == "organization:" + org_id
        with closing(sqlite3.connect(home / organization.DATABASE)) as con:
            con.row_factory = sqlite3.Row
            target = con.execute(
                """SELECT t.status,t.outcome_revision,t.audited_revision,p.state
                   FROM organization_propagation_target t
                   JOIN organization_propagation p ON p.id=t.intent"""
            ).fetchone()
            assert target["status"] == "updated"
            assert target["state"] == "completed"
            assert target["audited_revision"] < target["outcome_revision"]
            assert con.execute(
                "SELECT count(*) FROM organization_event WHERE action LIKE 'workspace_member_%'"
            ).fetchone()[0] == 0
        with closing(sqlite3.connect(home / organization.DATABASE)) as con, con:
            con.execute("DROP TRIGGER fail_organization_propagation_audit")
        _request(
            org_client, "GET", "/desktop/api/organization", 200, _headers(OWNER),
            origin="http://localhost",
        )
        with closing(sqlite3.connect(home / organization.DATABASE)) as con:
            con.row_factory = sqlite3.Row
            target = con.execute(
                "SELECT audited_revision,outcome_revision FROM organization_propagation_target"
            ).fetchone()
            assert target["audited_revision"] == target["outcome_revision"]
            assert con.execute(
                "SELECT count(*) FROM organization_event WHERE action='workspace_member_suspended'"
            ).fetchone()[0] == 1
        _request(
            org_client, "GET", "/desktop/api/organization", 200, _headers(OWNER),
            origin="http://localhost",
        )
        with closing(sqlite3.connect(home / organization.DATABASE)) as con:
            assert con.execute(
                "SELECT count(*) FROM organization_event WHERE action='workspace_member_suspended'"
            ).fetchone()[0] == 1


def test_organization_workspace_role_rolls_back_workspace_audit_and_retries_org_audit(tmp_path, monkeypatch):
    home, org_client, member_id, org_cookie = _organization_fixture(tmp_path, monkeypatch)
    with ExitStack() as cleanup:
        child = _linked_child_workspace(
            home, "Role Child", "role-child-owner-governance-000",
            owner_email="role-owner@example.test", member_email="role-member@example.test",
            member_id=member_id, org_cookie=org_cookie,
        )
        _close(child.app, cleanup)
        workspace_id = child.identity["id"]
        account_id = child.account["id"]
        role_url = f"/desktop/api/organization/members/{member_id}/workspace-role"

        with closing(sqlite3.connect(child.directory / "institution.sqlite")) as con, con:
            con.execute(
                """CREATE TRIGGER fail_workspace_role_event
                   BEFORE INSERT ON team_membership_event
                   WHEN NEW.action='organization_role_changed'
                   BEGIN SELECT RAISE(ABORT,'forced workspace audit failure'); END"""
            )
        failed = org_client.post(
            role_url, headers=_headers(OWNER), json={"workspace": workspace_id, "role": "contributor"},
        )
        assert failed.status_code == 503
        assert _workspace_account_row(child.directory, account_id)["role"] == "viewer"
        assert not any(event["action"] == "organization_role_changed"
                       for event in _workspace_events(child.directory))
        with closing(sqlite3.connect(home / organization.DATABASE)) as con:
            assert con.execute(
                "SELECT count(*) FROM organization_audit_outbox WHERE action='workspace_role_changed'"
            ).fetchone()[0] == 0
            assert con.execute(
                "SELECT count(*) FROM organization_event WHERE action='workspace_role_changed'"
            ).fetchone()[0] == 0
        with closing(sqlite3.connect(child.directory / "institution.sqlite")) as con, con:
            con.execute("DROP TRIGGER fail_workspace_role_event")

        with closing(sqlite3.connect(home / organization.DATABASE)) as con, con:
            con.execute(
                """CREATE TRIGGER fail_organization_role_audit
                   BEFORE INSERT ON organization_event
                   WHEN NEW.action='workspace_role_changed'
                   BEGIN SELECT RAISE(ABORT,'forced organization audit failure'); END"""
            )
        failed = org_client.post(
            role_url, headers=_headers(OWNER), json={"workspace": workspace_id, "role": "contributor"},
        )
        assert failed.status_code == 503
        assert _workspace_account_row(child.directory, account_id)["role"] == "contributor"
        child_events = _workspace_events(child.directory)
        assert sum(1 for event in child_events
                   if event["action"] == "organization_role_changed"
                   and event["subject"] == account_id
                   and event["detail"] == "viewer -> contributor") == 1
        with closing(sqlite3.connect(home / organization.DATABASE)) as con:
            con.row_factory = sqlite3.Row
            outbox = con.execute(
                "SELECT action,workspace,detail FROM organization_audit_outbox"
            ).fetchall()
            assert len(outbox) == 1
            assert outbox[0]["action"] == "workspace_role_changed"
            assert outbox[0]["workspace"] == workspace_id
            assert "viewer->contributor" in outbox[0]["detail"]
            assert con.execute(
                "SELECT count(*) FROM organization_event WHERE action='workspace_role_changed'"
            ).fetchone()[0] == 0
        with closing(sqlite3.connect(home / organization.DATABASE)) as con, con:
            con.execute("DROP TRIGGER fail_organization_role_audit")

        _request(
            org_client, "GET", "/desktop/api/organization", 200, _headers(OWNER),
            origin="http://localhost",
        )
        with closing(sqlite3.connect(home / organization.DATABASE)) as con:
            con.row_factory = sqlite3.Row
            events = con.execute(
                "SELECT workspace,detail FROM organization_event WHERE action='workspace_role_changed'"
            ).fetchall()
            assert len(events) == 1
            assert events[0]["workspace"] == workspace_id
            assert "viewer->contributor" in events[0]["detail"]
            assert con.execute("SELECT count(*) FROM organization_audit_outbox").fetchone()[0] == 0
        _request(
            org_client, "GET", "/desktop/api/organization", 200, _headers(OWNER),
            origin="http://localhost",
        )
        with closing(sqlite3.connect(home / organization.DATABASE)) as con:
            assert con.execute(
                "SELECT count(*) FROM organization_event WHERE action='workspace_role_changed'"
            ).fetchone()[0] == 1
        same = org_client.post(
            role_url, headers=_headers(OWNER), json={"workspace": workspace_id, "role": "contributor"},
        )
        assert same.status_code == 200, same.get_data(as_text=True)
        with closing(sqlite3.connect(home / organization.DATABASE)) as con:
            assert con.execute(
                "SELECT count(*) FROM organization_event WHERE action='workspace_role_changed'"
            ).fetchone()[0] == 1
            assert con.execute("SELECT count(*) FROM organization_audit_outbox").fetchone()[0] == 0


def test_organization_propagation_ignores_links_revoked_for_unrelated_causes(tmp_path, monkeypatch):
    home, org_client, member_id, org_cookie = _organization_fixture(tmp_path, monkeypatch)
    with ExitStack() as cleanup:
        child = _linked_child_workspace(
            home, "Unenrolled Child", "unenrolled-child-owner-governance-000",
            owner_email="unenrolled-owner@example.test", member_email="unenrolled-member@example.test",
            member_id=member_id, org_cookie=org_cookie,
        )
        _close(child.app, cleanup)
        before = _workspace_account_row(child.directory, child.account["id"])
        unenrolled = org_client.delete(
            f"/desktop/api/organization/workspaces/{child.identity['id']}",
            headers=_headers(OWNER),
        )
        assert unenrolled.status_code == 200, unenrolled.get_data(as_text=True)
        with closing(sqlite3.connect(home / organization.DATABASE)) as con:
            con.row_factory = sqlite3.Row
            organization_id = con.execute("SELECT id FROM organization LIMIT 1").fetchone()["id"]
            link = con.execute(
                "SELECT state,revocation_cause FROM organization_link WHERE member=? AND workspace=?",
                (member_id, child.identity["id"]),
            ).fetchone()
            assert (link["state"], link["revocation_cause"]) == ("revoked", "workspace_unenrolled")
        assert _workspace_suspension(child.directory, child.account["id"]) is None
        _enroll_child(home, child.directory, child.owner_key)
        with closing(sqlite3.connect(home / organization.DATABASE)) as con:
            con.row_factory = sqlite3.Row
            assert organization._member_link_targets(con, organization_id, member_id) == []
            stale = organization._member_link_targets(
                con, organization_id, member_id, revoked_causes=("workspace_unenrolled",),
            )
            assert [item["account"] for item in stale] == [child.account["id"]]

        suspended = org_client.post(
            f"/desktop/api/organization/members/{member_id}/suspend",
            headers=_headers(OWNER), json={"propagate": True},
        )
        assert suspended.status_code == 200, suspended.get_data(as_text=True)
        assert suspended.json["propagation"] == []
        assert _workspace_suspension(child.directory, child.account["id"]) is None
        reactivated = org_client.post(
            f"/desktop/api/organization/members/{member_id}/reactivate",
            headers=_headers(OWNER), json={"propagate": True},
        )
        assert reactivated.status_code == 200, reactivated.get_data(as_text=True)
        assert reactivated.json["propagation"] == []
        removed = org_client.delete(
            f"/desktop/api/organization/members/{member_id}",
            headers=_headers(OWNER), json={"propagate": True},
        )
        assert removed.status_code == 200, removed.get_data(as_text=True)
        assert removed.json["propagation"] == []
        after = _workspace_account_row(child.directory, child.account["id"])
        assert after["removed"] is None
        assert after["password_hash"] == before["password_hash"]


def test_organization_propagated_removal_matches_complete_local_member_cleanup(tmp_path, monkeypatch):
    home, org_client, member_id, org_cookie = _organization_fixture(tmp_path, monkeypatch)
    with ExitStack() as cleanup:
        propagated = _linked_child_workspace(
            home, "Propagated Cleanup", "cleanup-propagated-owner-governance-000",
            owner_email="cleanup-propagated-owner@example.test",
            member_email="cleanup-propagated-member@example.test",
            member_id=member_id, org_cookie=org_cookie,
        )
        _close(propagated.app, cleanup)
        _seed_member_cleanup_state(propagated.directory, propagated.account["id"])

        local_directory = home / "workspaces" / uuid4().hex
        local_key = "cleanup-local-owner-governance-000"
        _workspace(local_directory, "Local Cleanup", local_key)
        local_app = _workspace_app(home, local_directory, local_key, "Local Cleanup")
        _close(local_app, cleanup)
        local_owner = local_app.test_client()
        _make_child_owner(local_owner, local_key, "cleanup-local-owner@example.test")
        local_member = local_app.test_client()
        local_account = _make_child_viewer(
            local_member, local_key, "cleanup-local-member@example.test",
        )
        _seed_member_cleanup_state(local_directory, local_account["id"], suspended=False)

        removed = org_client.delete(
            f"/desktop/api/organization/members/{member_id}",
            headers=_headers(OWNER), json={"propagate": True},
        )
        assert removed.status_code == 200, removed.get_data(as_text=True)
        results = {item["workspace"]: item for item in removed.json["propagation"]}
        assert results[propagated.identity["id"]]["status"] == "updated"
        _assert_member_cleanup(propagated.directory, propagated.account["id"])

        local_auth = TEAM | {"Authorization": "Bearer " + local_key}
        _request(
            local_owner, "DELETE", f"/api/team/members/{local_account['id']}", 204,
            local_auth, json={},
        )
        _assert_member_cleanup(local_directory, local_account["id"])


def _manifest_work(collection, uid):
    manifest = json.loads((collection / "manifest.json").read_text(encoding="utf8"))
    return next(item for item in manifest["works"] if item["id"] == uid)


def test_suspended_members_cannot_complete_background_work(tmp_path, monkeypatch):
    from werkzeug.exceptions import HTTPException

    con = sqlite3.connect(":memory:")
    con.row_factory = sqlite3.Row
    con.executescript("""
        CREATE TABLE team_member(id TEXT PRIMARY KEY, role TEXT NOT NULL, removed REAL,
            password_hash TEXT NOT NULL DEFAULT '');
        CREATE TABLE team_session(token_hash TEXT PRIMARY KEY, member TEXT NOT NULL, expires REAL NOT NULL);
        CREATE TABLE action(id TEXT PRIMARY KEY, status TEXT, decision TEXT);
        CREATE TABLE social_publication(id TEXT PRIMARY KEY, actor TEXT, state TEXT,
            final_sent INTEGER NOT NULL DEFAULT 0, session BLOB, error TEXT);
        CREATE TABLE video_editor_job(id TEXT PRIMARY KEY, actor TEXT, state TEXT, error TEXT);
        CREATE TABLE library_ai_draft(id TEXT PRIMARY KEY, requested_member TEXT, state TEXT, error TEXT);
        CREATE TABLE caption_job(id TEXT PRIMARY KEY, requested_member TEXT, state TEXT, error TEXT);
        CREATE TABLE live_series_translation(id TEXT PRIMARY KEY, member TEXT, state TEXT, error TEXT);
        CREATE TABLE studio_script_job(id TEXT PRIMARY KEY, requested_member TEXT, state TEXT, error TEXT);
    """)
    con.executescript("""
        INSERT INTO team_member(id,role) VALUES('m1','contributor'),('m2','admin');
        INSERT INTO team_session(token_hash,member,expires) VALUES('s1','m1',9999999999),('s2','m2',9999999999);
        INSERT INTO action(id,status,decision) VALUES
            ('sp1','waiting',NULL),('d1','waiting',NULL),('c1','eligible',NULL),('l1','waiting',NULL),
            ('s1-job','eligible',NULL),('sp-other','waiting',NULL);
        INSERT INTO social_publication(id,actor,state,final_sent,session,error) VALUES
            ('sp1','team:m1','queued',0,X'00',NULL),('sp-other','team:m2','queued',0,NULL,NULL);
        INSERT INTO video_editor_job(id,actor,state) VALUES('ve1','team:m1','rendering');
        INSERT INTO library_ai_draft(id,requested_member,state) VALUES('d1','m1','running');
        INSERT INTO caption_job(id,requested_member,state) VALUES('c1','m1','queued');
        INSERT INTO live_series_translation(id,member,state) VALUES('l1','m1','queued');
        INSERT INTO studio_script_job(id,requested_member,state) VALUES('s1-job','m1','running');
    """)
    assert team_accounts.suspend_account(con, "m1", "manual", at=10.0) is True
    suspended = con.execute("SELECT reason,at FROM team_member_suspension WHERE member='m1'").fetchone()
    assert (suspended["reason"], suspended["at"]) == ("manual", 10.0)
    assert [row["member"] for row in con.execute("SELECT member FROM team_session ORDER BY member")] == ["m2"]
    assert team_accounts.active_member(con, "m1") is None
    assert team_accounts.active_member(con, "m2") is not None
    assert con.execute("SELECT state,session,error FROM social_publication WHERE id='sp1'").fetchone()[:] == (
        "canceled", None, "Your team account is suspended.")
    assert con.execute("SELECT status,decision FROM action WHERE id='sp1'").fetchone()[:] == (
        "canceled", "suspended")
    assert con.execute("SELECT state,error FROM video_editor_job WHERE id='ve1'").fetchone()[:] == (
        "failed", "Your team account is suspended.")
    for table in ("library_ai_draft", "caption_job", "studio_script_job"):
        assert con.execute(f"SELECT state,error FROM {table} WHERE requested_member='m1'").fetchone()[:] == (
            "blocked", "Your team account is suspended.")
    assert con.execute("SELECT state,error FROM live_series_translation WHERE id='l1'").fetchone()[:] == (
        "blocked", "Your team account is suspended.")
    for action_id in ("d1", "c1", "l1", "s1-job"):
        assert con.execute("SELECT status,decision FROM action WHERE id=?", (action_id,)).fetchone()[:] == (
            "canceled", "suspended")
    assert con.execute("SELECT state FROM social_publication WHERE id='sp-other'").fetchone()[0] == "queued"
    assert con.execute("SELECT status FROM action WHERE id='sp-other'").fetchone()[0] == "waiting"
    team_accounts._cancel_member_jobs(con, "m2", "removed")
    assert con.execute("SELECT state,error FROM social_publication WHERE id='sp-other'").fetchone()[:] == (
        "canceled", "Your team membership is no longer active.")
    assert con.execute("SELECT status,decision FROM action WHERE id='sp-other'").fetchone()[:] == (
        "canceled", "removed")
    con.close()

    home, workspace, org_client, app, operator, auth, collection = _setup(tmp_path, monkeypatch)
    fixture = tmp_path / "suspended.mp4"
    make_fixture(fixture)
    with ExitStack() as cleanup:
        _close(app, cleanup)
        uid = _upload_operator(operator, auth, fixture, "Suspended work")
        client, member = _member(app, operator, auth, "Suspended Admin", "admin")
        with closing(sqlite3.connect(tmp_path / "station.sqlite")) as db:
            db.row_factory = sqlite3.Row
            db.execute("PRAGMA busy_timeout=30000")
            assert team_accounts.suspend_account(db, member["id"], "manual")
            db.commit()
        with closing(sqlite3.connect(tmp_path / "station.sqlite")) as db:
            db.row_factory = sqlite3.Row
            assert team_accounts.active_member(db, member["id"]) is None
            assert team_accounts.effective_role(db, member["id"]) is None
            row = {"id": member["id"], "role": "admin"}
            assert team_accounts.member_can(db, row, "details", work_id=uid) is False
            assert team_accounts.work_capabilities(db, row, uid) == set()
            assert team_accounts.effective_member_capabilities(db, row) == []
            assert team_ai_policy.restriction(db, "caption", member["id"]) == (
                "Your team account is suspended or no longer active.")
        _request(client, "GET", "/api/team/account", 401, SESSION)
        _request(client, "GET", f"/api/library/work/{uid}/timeline", 404, SESSION)
        ai_payload = _request(operator, "GET", "/api/team/ai", headers=auth)
        assert member["id"] not in {item["id"] for item in ai_payload["members"]}

        pub_con = sqlite3.connect(":memory:")
        pub_con.row_factory = sqlite3.Row
        pub_con.executescript("""
            CREATE TABLE team_member(id TEXT PRIMARY KEY, role TEXT NOT NULL, removed REAL,
                password_hash TEXT NOT NULL DEFAULT '');
            CREATE TABLE team_member_role_override(member TEXT PRIMARY KEY);
            CREATE TABLE team_group_member(team_group TEXT, member TEXT);
            CREATE TABLE team_group_role(team_group TEXT PRIMARY KEY, role TEXT);
            CREATE TABLE action(id TEXT PRIMARY KEY, status TEXT);
            CREATE TABLE social_publication(id TEXT PRIMARY KEY, state TEXT);
            INSERT INTO team_member(id,role) VALUES('m1','contributor');
            INSERT INTO action(id,status) VALUES('job1','eligible');
            INSERT INTO social_publication(id,state) VALUES('job1','queued');
        """)
        team_accounts.initialize_suspension(pub_con)
        pub_con.execute("INSERT INTO team_member_suspension(member,reason,at) VALUES('m1','manual',1)")
        connection = SimpleNamespace(owner="", authorize=lambda con, connection_id: None)
        publisher = object.__new__(social_publication.Publisher)
        publisher.grant = lambda job: connection
        publisher.stop = threading.Event()
        publisher.sharing_access = lambda *args, **kwargs: {}
        publisher.find_work = lambda work: None
        job = {"id": "job1", "connection": "conn1", "work": "work1", "actor": "team:m1",
               "metadata": json.dumps({"visibility": "public"})}
        try:
            publisher.authorize(pub_con, job)
        except HTTPException as error:
            assert error.code == 403
            assert "no longer has access" in error.description
        else:
            raise AssertionError("A suspended member retained an outbound publication.")
        pub_con.close()


def test_media_mutations_reauthorize_before_commit(tmp_path, monkeypatch):
    home, workspace, org_client, app, operator, auth, collection = _setup(tmp_path, monkeypatch)
    fixture = tmp_path / "media.mp4"
    make_fixture(fixture)
    wav = tmp_path / "alternate.wav"
    subprocess.run(
        ["ffmpeg", "-nostdin", "-v", "error", "-f", "lavfi", "-i", "sine=frequency=440:duration=1", str(wav)],
        check=True, timeout=30,
    )
    database = tmp_path / "station.sqlite"

    def suspend(member_id):
        with closing(sqlite3.connect(database)) as con:
            con.execute("PRAGMA busy_timeout=30000")
            assert team_accounts.suspend_account(con, member_id, "manual")
            con.commit()

    with ExitStack() as cleanup:
        _close(app, cleanup)
        uid = _upload_operator(operator, auth, fixture, "Stale media")
        before = _version(collection, uid)
        work_before = _manifest_work(collection, uid)

        trimmer, trimmer_record = _member(app, operator, auth, "Stale Trimmer", "contributor")
        _work_grant(operator, auth, trimmer_record["id"], uid,
                    {"permission": "view", "capabilities": ["media"]})
        original_trim_prepare = library_editing.prepare_screening
        trim_calls = []

        def trim_prepare(*args, **kwargs):
            if not trim_calls:
                trim_calls.append(True)
                with closing(sqlite3.connect(database)) as con:
                    con.execute("PRAGMA busy_timeout=30000")
                    con.execute("DELETE FROM team_work_grant WHERE member=? AND work=?",
                                (trimmer_record["id"], uid))
                    con.commit()
            return original_trim_prepare(*args, **kwargs)

        monkeypatch.setattr(library_editing, "prepare_screening", trim_prepare)
        _request(trimmer, "POST", f"/api/library/work/{uid}/editing/trim", 404, SESSION,
                 json={"version": before, "start": 0, "end": 500})
        monkeypatch.setattr(library_editing, "prepare_screening", original_trim_prepare)
        assert trim_calls == [True]
        assert _version(collection, uid) == before

        audio_member, audio_record = _member(app, operator, auth, "Stale Audio", "admin")
        original_render_audio = library_audio.render_audio
        audio_calls = []

        def audio_render(*args, **kwargs):
            if not audio_calls:
                audio_calls.append(True)
                suspend(audio_record["id"])
            return original_render_audio(*args, **kwargs)

        monkeypatch.setattr(library_audio, "render_audio", audio_render)
        with wav.open("rb") as stream:
            response = audio_member.post(
                f"/api/library/work/{uid}/audio-tracks", base_url=ORIGIN, headers=SESSION,
                data={"track": (stream, "alternate.wav"), "language": "fr", "kind": "dubbed",
                      "version": before, "revision": ""},
            )
        monkeypatch.setattr(library_audio, "render_audio", original_render_audio)
        assert response.status_code in (403, 404), response.get_data(as_text=True)
        assert audio_calls == [True]
        assert _version(collection, uid) == before
        assert library_audio.tracks_for(_manifest_work(collection, uid)) == []

        thumb_member, thumb_record = _member(app, operator, auth, "Stale Thumbnail", "admin")
        playback_sha = next(item["sha256"] for item in work_before["files"] if item["role"] == "playback")
        original_subprocess = library_thumbnail.subprocess
        thumb_calls = []

        def thumb_run(*args, **kwargs):
            if not thumb_calls:
                thumb_calls.append(True)
                suspend(thumb_record["id"])
            return subprocess.run(*args, **kwargs)

        monkeypatch.setattr(
            library_thumbnail, "subprocess",
            SimpleNamespace(run=thumb_run, TimeoutExpired=subprocess.TimeoutExpired),
        )
        response = thumb_member.post(
            f"/api/library/work/{uid}/thumbnail", base_url=ORIGIN, headers=SESSION,
            json={"seconds": 0, "media": playback_sha},
        )
        monkeypatch.setattr(library_thumbnail, "subprocess", original_subprocess)
        assert response.status_code == 404, response.get_data(as_text=True)
        assert thumb_calls == [True]
        with closing(sqlite3.connect(database)) as con:
            con.row_factory = sqlite3.Row
            assert con.execute("SELECT object FROM library_thumbnail WHERE work=?", (uid,)).fetchone() is None
        assert _version(collection, uid) == before

        replace_member, replace_record = _member(app, operator, auth, "Stale Versions", "admin")
        original_version_prepare = library_versions.prepare_screening
        original_hdr_prepare = library_versions.prepare_hdr_playback
        version_calls = []

        def version_prepare(*args, **kwargs):
            if not version_calls:
                version_calls.append(True)
                suspend(replace_record["id"])
            return original_version_prepare(*args, **kwargs)

        monkeypatch.setattr(library_versions, "prepare_screening", version_prepare)
        monkeypatch.setattr(library_versions, "prepare_hdr_playback", lambda *args, **kwargs: None)
        with fixture.open("rb") as stream:
            response = replace_member.post(
                f"/api/library/work/{uid}/versions", base_url=ORIGIN, headers=SESSION,
                data={"video": (stream, "replacement.mp4"), "current": before},
            )
        monkeypatch.setattr(library_versions, "prepare_screening", original_version_prepare)
        monkeypatch.setattr(library_versions, "prepare_hdr_playback", original_hdr_prepare)
        assert response.status_code in (403, 404), response.get_data(as_text=True)
        assert version_calls == [True]
        assert _version(collection, uid) == before

        hdr_member, hdr_record = _member(app, operator, auth, "Stale HDR", "admin")
        original_retained = library_versions.prepare_retained_hdr
        hdr_calls = []

        def prepare_retained(*args, **kwargs):
            hdr_calls.append(True)
            suspend(hdr_record["id"])
            return ("prepared", [])

        monkeypatch.setattr(library_versions, "prepare_retained_hdr", prepare_retained)
        response = hdr_member.post(
            f"/api/library/work/{uid}/versions/prepare-hdr", base_url=ORIGIN, headers=SESSION,
            json={"current": before},
        )
        monkeypatch.setattr(library_versions, "prepare_retained_hdr", original_retained)
        assert response.status_code == 404, response.get_data(as_text=True)
        assert hdr_calls == [True]
        assert _version(collection, uid) == before
        assert _manifest_work(collection, uid).get("hdr_status") is None
        assert _manifest_work(collection, uid) == work_before


def test_scoped_sharing_context_and_suspended_members_fail_closed(tmp_path, monkeypatch):
    from werkzeug.exceptions import HTTPException

    home, workspace, org_client, app, operator, auth, collection = _setup(tmp_path, monkeypatch)
    fixture = tmp_path / "scoped-context.mp4"
    make_fixture(fixture)
    dummy = Flask("sharing-policy-access-test")
    with ExitStack() as cleanup:
        _close(app, cleanup)
        admin, admin_record = _member(app, operator, auth, "Scoped Context Admin", "admin")
        suspended, suspended_record = _member(app, operator, auth, "Scoped Context Suspended", "admin")
        root = _folder(operator, auth, "Scoped context root")
        outside = _folder(operator, auth, "Scoped context outside")
        inside_work = _upload_operator(operator, auth, fixture, "Scoped context inside")
        outside_work = _upload_operator(operator, auth, fixture, "Scoped context outside work")
        _place(operator, auth, [inside_work], root)
        _place(operator, auth, [outside_work], outside)
        open_rule = _open_rule()
        scopes = {root: {"admin": _rule(["private"], domains=False, outbound=False, file_links=False)}}
        _set_policy(operator, auth, {"admin": open_rule, "contributor": open_rule}, scopes=scopes)
        with closing(sqlite3.connect(tmp_path / "station.sqlite")) as con:
            con.execute("PRAGMA busy_timeout=30000")
            assert team_accounts.suspend_account(con, suspended_record["id"], "manual")
            con.commit()
        _request(admin, "GET", f"/api/library/work/{inside_work}/file-links", 403, SESSION)
        _request(admin, "GET", f"/api/library/work/{outside_work}/file-links", 200, SESSION)

        @contextmanager
        def tx():
            con = sqlite3.connect(tmp_path / "station.sqlite", timeout=5)
            con.row_factory = sqlite3.Row
            try:
                yield con
            finally:
                con.close()

        current = {"member": {"id": admin_record["id"], "role": "admin"}}
        access, enforce = team_sharing_policy.register(
            dummy, tx, ORIGIN, lambda con: current["member"], lambda con: None,
        )
        with closing(sqlite3.connect(tmp_path / "station.sqlite")) as con:
            con.row_factory = sqlite3.Row
            no_context = access(con)
            assert no_context["modes"] == ["private"]
            assert no_context["domains"] is False
            assert no_context["outbound"] is False
            assert no_context["file_links"] is False
            inside = access(con, work=inside_work)
            assert inside["modes"] == ["private"] and inside["outbound"] is False
            by_folder = access(con, folder=root)
            assert by_folder["modes"] == ["private"] and by_folder["outbound"] is False
            outside_access = access(con, work=outside_work)
            assert set(outside_access["modes"]) == set(team_sharing_policy.MODES)
            assert outside_access["domains"] is True
            assert outside_access["outbound"] is True
            assert outside_access["file_links"] is True
            assert access(con, folder=outside)["outbound"] is True
            try:
                enforce(con, feature="outbound")
            except HTTPException as error:
                assert error.code == 403
            else:
                raise AssertionError("A scoped sharing restriction did not fail closed without context.")
            current["member"] = {"id": suspended_record["id"], "role": "admin"}
            suspended_access = access(con)
            assert suspended_access["modes"] == ["private"]
            assert suspended_access["domains"] is False
            assert suspended_access["outbound"] is False
            assert suspended_access["file_links"] is False
            current["member"] = {"id": admin_record["id"], "role": "admin"}


def test_organization_folder_scope_validation_and_cross_workspace_resolution(tmp_path, monkeypatch):
    monkeypatch.setenv("CUEPORCH_PUBLIC_URL", ORIGIN)
    monkeypatch.setattr("institution.library_worker.start", lambda *_: None)
    home = tmp_path / "primary"
    workspace = _workspace(home, "Primary station", OWNER)
    org_client = _app(home, OWNER).test_client()
    created = org_client.post(
        "/desktop/api/organization", headers=_headers(OWNER), json={"name": "Cross workspace folder org"},
    )
    assert created.status_code == 201, created.get_data(as_text=True)
    child = home / "workspaces" / uuid4().hex
    child_key = "child-owner-governance-matrix-000"
    child_workspace = _workspace(child, "Child station", child_key)
    _enroll_child(home, child, child_key)

    def governance_app(directory, operator, name, workspace_id):
        (directory / "collection" / "objects").mkdir(parents=True, exist_ok=True)
        dump(
            directory / "collection" / "manifest.json",
            {"schema": 1, "institution": name, "works": []},
        )
        return create_app(
            directory / "collection", directory / "institution.sqlite", operator, name,
            organization_policy=lambda: WorkspaceSharingPolicy(home, workspace_id),
        )

    primary_app = governance_app(home, OWNER, "Primary station", workspace["id"])
    child_app = governance_app(child, child_key, "Child station", child_workspace["id"])
    fixture = tmp_path / "cross-workspace.mp4"
    make_fixture(fixture)
    with ExitStack() as cleanup:
        _close(primary_app, cleanup)
        _close(child_app, cleanup)
        primary = primary_app.test_client()
        child_client = child_app.test_client()
        primary_auth = TEAM | {"Authorization": "Bearer " + OWNER}
        child_auth = TEAM | {"Authorization": "Bearer " + child_key}
        open_rule = _open_rule()
        _set_policy(child_client, child_auth, {"admin": open_rule, "contributor": open_rule})
        primary_restricted = _folder(primary, primary_auth, "Restricted")
        primary_work = _upload_operator(primary, primary_auth, fixture, "Primary restricted")
        _place(primary, primary_auth, [primary_work], primary_restricted)
        org_rules = {"admin": open_rule, "contributor": open_rule}
        scoped_rule = _rule(["private"], domains=False, outbound=False, file_links=False)
        state = _request(org_client, "GET", "/desktop/api/organization", headers=_headers(OWNER))
        revision = state["policy"]["revision"]
        bad_raw = org_client.post(
            "/desktop/api/organization/policy", headers=_headers(OWNER),
            json={"enabled": True, "revision": revision, "rules": org_rules,
                  "scopes": {primary_restricted: {"contributor": scoped_rule}}},
        )
        assert bad_raw.status_code == 400, bad_raw.get_data(as_text=True)
        assert "workspace-independent folder paths" in bad_raw.get_data(as_text=True)
        bad_missing = org_client.post(
            "/desktop/api/organization/policy", headers=_headers(OWNER),
            json={"enabled": True, "revision": revision, "rules": org_rules,
                  "scopes": {"path:/Missing": {"contributor": scoped_rule}}},
        )
        assert bad_missing.status_code == 400, bad_missing.get_data(as_text=True)
        assert "Choose an existing folder path" in bad_missing.get_data(as_text=True)
        published = org_client.post(
            "/desktop/api/organization/policy", headers=_headers(OWNER),
            json={"enabled": True, "revision": revision, "rules": org_rules,
                  "scopes": {"path:/Restricted": {"contributor": scoped_rule}}},
        )
        assert published.status_code == 200, published.get_data(as_text=True)
        policy_revision = published.json["policy"]["revision"]
        accepted = _request(
            primary, "POST", "/api/team/organization-policy/accept", 200, primary_auth,
            json={"revision": policy_revision},
        )
        assert accepted["decision"] == "accepted"
        refused = _request(
            child_client, "POST", "/api/team/organization-policy/accept", 409, child_auth,
            json={"revision": policy_revision},
        )
        assert "Create every folder used by the organization sharing policy before accepting it." in (
            refused.get_data(as_text=True))
        child_restricted = _folder(child_client, child_auth, "Restricted")
        child_outside = _folder(child_client, child_auth, "Outside")
        assert child_restricted != primary_restricted
        accepted_child = _request(
            child_client, "POST", "/api/team/organization-policy/accept", 200, child_auth,
            json={"revision": policy_revision},
        )
        assert accepted_child["decision"] == "accepted"
        _, child_record = _member(child_app, child_client, child_auth, "Child Contributor", "contributor")
        child_work = _upload_operator(child_client, child_auth, fixture, "Child restricted")
        child_outside_work = _upload_operator(child_client, child_auth, fixture, "Child outside")
        _place(child_client, child_auth, [child_work], child_restricted)
        _place(child_client, child_auth, [child_outside_work], child_outside)

        dummy = Flask("organization-scope-access-test")

        @contextmanager
        def child_tx():
            con = sqlite3.connect(child / "institution.sqlite", timeout=5)
            con.row_factory = sqlite3.Row
            try:
                yield con
            finally:
                con.close()

        access, _ = team_sharing_policy.register(
            dummy, child_tx, ORIGIN,
            lambda con: {"id": child_record["id"], "role": "contributor"},
            lambda con: None,
            organization_policy=lambda: WorkspaceSharingPolicy(home, child_workspace["id"]),
        )
        with closing(sqlite3.connect(child / "institution.sqlite")) as con:
            con.row_factory = sqlite3.Row
            restricted = access(con, work=child_work)
            assert restricted["modes"] == ["private"]
            assert restricted["domains"] is False
            assert restricted["outbound"] is False
            assert restricted["file_links"] is False
            restricted_folder = access(con, folder=child_restricted)
            assert restricted_folder["modes"] == ["private"]
            assert restricted_folder["outbound"] is False
            no_context = access(con)
            assert no_context["modes"] == ["private"]
            assert no_context["outbound"] is False
            allowed = access(con, work=child_outside_work)
            assert set(allowed["modes"]) == set(team_sharing_policy.MODES)
            assert allowed["outbound"] is True
            assert allowed["file_links"] is True
            outside_folder = access(con, folder=child_outside)
            assert outside_folder["outbound"] is True
