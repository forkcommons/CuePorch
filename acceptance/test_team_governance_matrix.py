"""Acceptance coverage for deeper team and organization governance."""

from contextlib import ExitStack, closing
import json
import secrets
import sqlite3
import subprocess
import threading
import time
from uuid import uuid4

from PIL import Image

import team_sharing_policy
import team_accounts
import team_ai_policy
import organization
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

        def join(self, timeout=None):
            if self.thread.is_alive():
                self.thread.join(timeout)

        def run(self):
            self.thread.start()

    def factory(*args, **kwargs):
        worker = DeferredThread(*args, **kwargs)
        created.append(worker)
        return worker

    monkeypatch.setattr("timeline_jobs.Thread", factory)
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
        _work_grant(operator, auth, viewer_record["id"], uid, {"permission": "edit"})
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

        scopes = {
            root: {"contributor": _rule(["private", "unlisted"])},
            "folder:" + child: {
                "contributor_plus": _rule(["private", "unlisted"]),
                "viewer": _rule(["private"], domains=False, outbound=False, file_links=False),
            },
            other: {"contributor": _rule(["private", "public"])},
        }
        saved = _set_policy(operator, auth, {"admin": open_rule, "contributor": open_rule}, scopes=scopes)
        assert saved["withdrawn"] == 0
        assert saved["scopes"] == scopes
        policy = _request(operator, "GET", "/api/team/sharing-policy", headers=auth)
        assert policy["scopes"] == scopes
        assert {item["id"] for item in policy["folders"]} >= {root, child, other}

        preserved = _request(
            operator, "PUT", "/api/team/sharing-policy", 200, auth,
            json={"revision": policy["revision"], "rules": policy["rules"]},
        )
        assert preserved["scopes"] == scopes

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
            "folder:" + child: scopes["folder:" + child],
            other: scopes[other],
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
            root: {"contributor": _rule(["private"], domains=False, outbound=False, file_links=False)},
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


def _workspace_app(home, directory, operator, name):
    (directory / "collection" / "objects").mkdir(parents=True, exist_ok=True)
    dump(
        directory / "collection" / "manifest.json",
        {"schema": 1, "institution": name, "works": []},
    )
    app = create_app(directory / "collection", directory / "institution.sqlite", operator, name)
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
