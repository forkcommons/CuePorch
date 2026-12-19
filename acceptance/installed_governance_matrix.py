"""Exercise team and organization governance against the installed service."""

from contextlib import closing
import hashlib
import json
from pathlib import Path
import sqlite3
import sys
from urllib.parse import quote
from uuid import uuid4

import requests

sys.path.insert(0, str(Path(__file__).resolve().parent))

from installed_team_accounts import PASSWORD as TEAM_PASSWORD, TEAM


TEAM_MUTATION = {"X-CuePorch-Team": "1"}
ORGANIZATION_PASSWORD = "Governance organization member password!"
MODES = ("private", "password", "unlisted", "public", "embed_only")
ROLE_CAPABILITIES = {
    "owner": ["upload", "details", "media", "publish", "live", "comment", "folders"],
    "admin": ["upload", "details", "media", "publish", "live", "comment", "folders"],
    "contributor_plus": ["upload", "details", "media", "publish", "live", "comment"],
    "contributor": ["upload", "details", "publish", "comment"],
    "viewer": [],
}


def _expect(response, status, context=""):
    prefix = f"{context}: " if context else ""
    assert response.status_code == status, (
        f"{prefix}{response.request.method} {response.url} returned "
        f"{response.status_code}: {response.text[:1000]}"
    )
    return response


def _call(client, method, url, status=200, *, headers=None, **kwargs):
    response = client.request(method, url, headers=headers, timeout=60, **kwargs)
    return _expect(response, status)


def _json(response, status=200, context=""):
    _expect(response, status, context)
    return response.json()


def _rule(modes, *, domains=True, outbound=True, file_links=True):
    return {
        "modes": list(modes),
        "domains": domains,
        "outbound": outbound,
        "file_links": file_links,
    }


def _open_rule():
    return _rule(MODES)


def _work_details_body(title):
    return {
        "title": title,
        "description": "Installed governance details fixture",
        "tags": [],
        "categories": [],
        "credits": [],
        "license": None,
        "rating": "unrated",
        "content": [],
        "advertisement": False,
        "realistic_ai": False,
    }


def _version(home, uid):
    manifest = json.loads((home / "collection" / "manifest.json").read_text(encoding="utf8"))
    work = next(item for item in manifest["works"] if item["id"] == uid)
    excluded = {
        "hdr_playback", "sdr_playback", "dolby_vision_playback", "chapter_picture",
    }
    files = [
        {key: value for key, value in item.items() if key != "text_kind"}
        for item in work["files"]
        if item.get("role") not in excluded
    ]
    return hashlib.sha256(json.dumps(files, sort_keys=True).encode()).hexdigest()


def _org_state(ctx):
    return _json(_call(
        requests, "GET", ctx["base"] + "/desktop/api/organization",
        headers=ctx["desktop_headers"],
    ))


def _upload_operator(ctx, title):
    with ctx["replacement"].open("rb") as stream:
        response = requests.post(
            ctx["base"] + "/api/library/uploads",
            headers=ctx["auth"],
            timeout=60,
            files={"file": (title + ".mp4", stream, "video/mp4")},
            data={
                "upload_id": uuid4().hex,
                "privacy": json.dumps({
                    "visibility": "private",
                    "embed": "disabled",
                    "domains": [],
                    "download": False,
                }),
            },
        )
    return _json(response, 201, "operator upload " + title)["id"]


def _upload_team(session, ctx, title, status=201):
    with ctx["replacement"].open("rb") as stream:
        response = session.post(
            ctx["base"] + "/api/team/uploads",
            headers=TEAM,
            timeout=60,
            files={"file": (title + ".mp4", stream, "video/mp4")},
            data={"upload_id": uuid4().hex},
        )
    _expect(response, status, "team upload " + title)
    return response.json() if status == 201 else None


def _folder(ctx, name, parent=None):
    response = _call(
        requests, "POST", ctx["base"] + "/api/library/folders", 201,
        headers=ctx["operator_headers"],
        json={"name": name, "parent": parent, "color": "#3266aa"},
    )
    return response.json()["id"]


def _place(ctx, works, folder):
    _call(
        requests, "PUT", ctx["base"] + "/api/library/placement", 204,
        headers=ctx["operator_headers"],
        json={"works": works, "folder": folder},
    )


def _set_policy(ctx, rules, *, scopes=None, status=200):
    current = _json(_call(
        requests, "GET", ctx["base"] + "/api/team/sharing-policy",
        headers=ctx["auth"],
    ))
    body = {"revision": current["revision"], "rules": rules}
    if scopes is not None:
        body["scopes"] = scopes
    return _call(
        requests, "PUT", ctx["base"] + "/api/team/sharing-policy", status,
        headers=ctx["operator_headers"], json=body,
    )


def _set_work_grant(ctx, member_id, work_id, body, status=204):
    return _call(
        requests, "PUT", f"{ctx['base']}/api/team/members/{member_id}/works/{work_id}",
        status, headers=ctx["operator_headers"], json=body,
    )


def _set_folder_grant(ctx, member_id, folder_id, body, status=204):
    return _call(
        requests, "PUT", f"{ctx['base']}/api/team/members/{member_id}/folders/{folder_id}",
        status, headers=ctx["operator_headers"], json=body,
    )


def _invite_and_join(ctx, key, role, *, owner=False):
    label = ctx["label"]
    email = f"gov-{key}-{label}@example.test"
    name = f"Governance {key.replace('_', ' ').title()} {label}"
    invitation = _json(_call(
        requests, "POST", ctx["base"] + "/api/team/invitations", 201,
        headers=ctx["operator_headers"],
        json={"email": email, "role": role, "send_email": False},
    ), 201, "team invitation " + key)
    session = requests.Session()
    joined = _json(_call(
        session, "POST", ctx["base"] + "/api/team/join", 201, headers=TEAM_MUTATION,
        json={
            "invitation": invitation["path"].split("#", 1)[1],
            "name": name,
            "password": TEAM_PASSWORD,
        },
    ), 201, "team join " + key)
    if owner:
        current = _json(_call(
            requests, "GET", ctx["base"] + "/api/team/members",
            headers=ctx["auth"],
        ))
        _call(
            requests, "PUT", ctx["base"] + "/api/team/owner/" + joined["id"], 204,
            headers=ctx["operator_headers"],
            json={"previous": current["ownership"]["owner"]},
        )
    ctx["sessions"][key] = session
    ctx["records"][key] = joined | {"email": email, "name": name}
    ctx["created_members"].append(joined["id"])
    return joined, session


def _org_member(payload, member_id):
    return next(item for item in payload["members"] if item["id"] == member_id)


def _workspace_account(payload, member_id, account_id):
    return next((
        item for item in payload["workspace_accounts"]
        if item["member"] == member_id and item["account"] == account_id
    ), None)


def _workspace_audit(ctx):
    return _json(_call(
        requests, "GET", ctx["base"] + "/api/team/audit", headers=ctx["auth"],
    ))["events"]


def _check_role_matrix(ctx):
    base = ctx["base"]
    sessions = ctx["sessions"]
    records = ctx["records"]
    roles = {
        "owner": "owner",
        "admin": "admin",
        "plus": "contributor_plus",
        "contributor": "contributor",
        "viewer": "viewer",
    }
    for key, role in roles.items():
        account = _json(_call(
            sessions[key], "GET", base + "/api/team/account", headers=TEAM,
        ))
        assert account["role"] == role
        assert account["role_capabilities"] == ROLE_CAPABILITIES[role]
        assert account["capabilities"] == ROLE_CAPABILITIES[role]
        expected = 200 if role in ("owner", "admin") else 403
        _call(sessions[key], "GET", base + "/api/team/members", expected, headers=TEAM)

    uploaded = {}
    for key, role in roles.items():
        response = _upload_team(
            sessions[key], ctx, f"Governance {role} {ctx['label']}",
            201 if role != "viewer" else 403,
        )
        if role != "viewer":
            assert response["visibility"] == "private"
            uploaded[key] = response["id"]
    _call(
        sessions["plus"], "GET",
        base + f"/api/library/work/{uploaded['plus']}/timeline", headers=TEAM,
    )
    _call(
        sessions["contributor"], "GET",
        base + f"/api/library/work/{uploaded['contributor']}/timeline", 404,
        headers=TEAM,
    )

    legacy = _upload_operator(ctx, f"Governance legacy {ctx['label']}")
    version = _version(ctx["home"], legacy)
    viewer_id = records["viewer"]["id"]
    _set_work_grant(ctx, viewer_id, legacy, {"permission": "comment"})
    account = _json(_call(
        sessions["viewer"], "GET", base + "/api/team/account", headers=TEAM,
    ))
    assert account["role"] == "viewer"
    assert account["role_capabilities"] == []
    assert account["capabilities"] == ["comment"]
    comments = _json(_call(
        sessions["viewer"], "GET",
        base + f"/team/video/{legacy}/comments/{version}", headers=TEAM,
    ))
    assert comments["comments"] == []
    _call(
        sessions["viewer"], "POST",
        base + f"/team/video/{legacy}/comments/{version}", 201, headers=TEAM,
        json={"body": "Installed viewer comment", "seconds": 1.0},
    )
    _call(
        sessions["viewer"], "PUT", base + f"/api/library/work/{legacy}/details", 404,
        headers=TEAM, json=_work_details_body("Viewer denied"),
    )
    _call(
        sessions["viewer"], "GET", base + f"/api/library/work/{legacy}/timeline", 404,
        headers=TEAM,
    )
    _call(
        sessions["viewer"], "PUT", base + f"/api/library/work/{legacy}/privacy", 404,
        headers=TEAM, json={"visibility": "unlisted", "embed": "anywhere"},
    )
    _call(
        sessions["viewer"], "GET", base + f"/api/library/work/{legacy}/file-links", 404,
        headers=TEAM,
    )
    invalid_viewer = _set_work_grant(
        ctx, viewer_id, legacy, {"permission": "view", "capabilities": ["details"]},
        status=400,
    )
    assert "Viewers can only be granted comment access." in invalid_viewer.text
    invalid_legacy = _set_work_grant(ctx, viewer_id, legacy, {"permission": "edit"}, status=400)
    assert "Viewers can only be granted comment access." in invalid_legacy.text
    assert _json(_call(
        sessions["viewer"], "GET", base + "/api/team/account", headers=TEAM,
    ))["capabilities"] == ["comment"]
    _call(
        sessions["viewer"], "PUT", base + f"/api/library/work/{legacy}/details", 404,
        headers=TEAM, json=_work_details_body("Viewer denied after legacy grant"),
    )

    _set_policy(ctx, {"admin": _open_rule(), "contributor": _open_rule()}, scopes={})
    contributor_id = records["contributor"]["id"]
    _set_work_grant(ctx, contributor_id, legacy, {"permission": "edit"})
    _call(
        sessions["contributor"], "PUT", base + f"/api/library/work/{legacy}/details",
        headers=TEAM, json=_work_details_body("Installed legacy contributor edit"),
    )
    privacy = _json(_call(
        sessions["contributor"], "PUT", base + f"/api/library/work/{legacy}/privacy",
        headers=TEAM, json={"visibility": "unlisted", "embed": "anywhere"},
    ))
    assert privacy["visibility"] == "unlisted"
    _call(
        sessions["contributor"], "GET", base + f"/api/library/work/{legacy}/file-links",
        headers=TEAM,
    )
    _call(
        sessions["contributor"], "GET", base + f"/api/library/work/{legacy}/timeline", 404,
        headers=TEAM,
    )

    _set_work_grant(
        ctx, contributor_id, legacy, {"permission": "view", "capabilities": ["details"]},
    )
    _call(
        sessions["contributor"], "PUT", base + f"/api/library/work/{legacy}/details",
        headers=TEAM, json=_work_details_body("Installed explicit details"),
    )
    _call(
        sessions["contributor"], "GET", base + f"/api/library/work/{legacy}/timeline", 404,
        headers=TEAM,
    )
    _call(
        sessions["contributor"], "PUT", base + f"/api/library/work/{legacy}/privacy", 404,
        headers=TEAM, json={"visibility": "unlisted", "embed": "anywhere"},
    )
    _call(
        sessions["contributor"], "GET", base + f"/api/library/work/{legacy}/file-links", 404,
        headers=TEAM,
    )
    _call(
        sessions["contributor"], "GET",
        base + f"/team/video/{legacy}/comments/{version}", 404, headers=TEAM,
    )

    _set_work_grant(
        ctx, contributor_id, legacy, {"permission": "view", "capabilities": ["publish"]},
    )
    _call(
        sessions["contributor"], "PUT", base + f"/api/library/work/{legacy}/privacy",
        headers=TEAM, json={"visibility": "unlisted", "embed": "anywhere"},
    )
    _call(
        sessions["contributor"], "GET", base + f"/api/library/work/{legacy}/file-links",
        headers=TEAM,
    )
    _call(
        sessions["contributor"], "PUT", base + f"/api/library/work/{legacy}/details", 404,
        headers=TEAM, json=_work_details_body("Installed denied details"),
    )
    _call(
        sessions["contributor"], "GET", base + f"/api/library/work/{legacy}/timeline", 404,
        headers=TEAM,
    )

    _set_work_grant(
        ctx, contributor_id, legacy, {"permission": "view", "capabilities": ["media"]},
    )
    _call(
        sessions["contributor"], "GET", base + f"/api/library/work/{legacy}/timeline",
        headers=TEAM,
    )
    _call(
        sessions["contributor"], "PUT", base + f"/api/library/work/{legacy}/details", 404,
        headers=TEAM, json=_work_details_body("Installed denied details"),
    )
    _call(
        sessions["contributor"], "PUT", base + f"/api/library/work/{legacy}/privacy", 404,
        headers=TEAM, json={"visibility": "unlisted", "embed": "anywhere"},
    )

    _set_work_grant(
        ctx, contributor_id, legacy, {"permission": "view", "capabilities": ["comment"]},
    )
    _call(
        sessions["contributor"], "POST",
        base + f"/team/video/{legacy}/comments/{version}", 201, headers=TEAM,
        json={"body": "Installed contributor comment", "seconds": 1.0},
    )
    _call(
        sessions["contributor"], "PUT", base + f"/api/library/work/{legacy}/details", 404,
        headers=TEAM, json=_work_details_body("Installed denied details"),
    )

    for key in ("owner", "admin", "plus"):
        _call(sessions[key], "POST", base + "/api/event-series", 201, headers=TEAM, json={})
    for key in ("contributor", "viewer"):
        _call(sessions[key], "POST", base + "/api/event-series", 403, headers=TEAM, json={})

    group = _json(_call(
        requests, "POST", base + "/api/team/groups", 201,
        headers=ctx["operator_headers"],
        json={
            "name": f"Governance plus group {ctx['label']}",
            "members": [viewer_id],
            "folders": [],
            "default_role": "contributor_plus",
        },
    ), 201, "plus group")
    ctx["groups"].append((group["id"], group["revision"]))
    roster = _json(_call(
        requests, "GET", base + "/api/team/members", headers=ctx["auth"],
    ))["members"]
    elevated = next(item for item in roster if item["id"] == viewer_id)
    assert elevated["effective_role"] == "contributor_plus"
    account = _json(_call(
        sessions["viewer"], "GET", base + "/api/team/account", headers=TEAM,
    ))
    assert account["role"] == "contributor_plus"
    assert account["role_capabilities"] == ROLE_CAPABILITIES["contributor_plus"]
    _upload_team(sessions["viewer"], ctx, f"Installed elevated upload {ctx['label']}")
    _call(
        requests, "DELETE", base + "/api/team/groups/" + group["id"], 204,
        headers=ctx["operator_headers"], json={"revision": group["revision"]},
    )
    ctx["groups"].remove((group["id"], group["revision"]))
    assert _json(_call(
        sessions["viewer"], "GET", base + "/api/team/account", headers=TEAM,
    ))["role"] == "viewer"

    folder = _folder(ctx, f"Governance group folder {ctx['label']}")
    folder_group = _json(_call(
        sessions["admin"], "POST", base + "/api/team/groups", 201, headers=TEAM,
        json={
            "name": f"Governance folder group {ctx['label']}",
            "members": [records["details"]["id"]],
            "folders": [folder],
            "folder_capabilities": {folder: ["details", "folders"]},
        },
    ), 201, "folder group")
    ctx["groups"].append((folder_group["id"], folder_group["revision"]))
    groups = _json(_call(
        sessions["admin"], "GET", base + "/api/team/groups", headers=TEAM,
    ))["groups"]
    saved = next(item for item in groups if item["id"] == folder_group["id"])
    assert saved["folder_capabilities"][folder] == ["details", "folders"]
    library = _json(_call(
        sessions["details"], "GET", base + "/api/team/library", headers=TEAM,
    ))
    assert folder in {item["id"] for item in library["folders"]}
    child = _json(_call(
        sessions["details"], "POST",
        base + f"/api/team/folders/{folder}/subfolders", 201, headers=TEAM,
        json={"name": f"Group child {ctx['label']}", "color": "#3277bb"},
    ), 201)["id"]
    _call(
        sessions["details"], "PUT", base + f"/api/team/folders/{child}/details",
        headers=TEAM,
        json={"name": f"Group child renamed {ctx['label']}", "color": "#3277bb"},
    )
    _call(
        sessions["admin"], "DELETE", base + "/api/team/groups/" + folder_group["id"],
        204, headers=TEAM, json={"revision": folder_group["revision"]},
    )
    ctx["groups"].remove((folder_group["id"], folder_group["revision"]))
    _call(
        sessions["details"], "POST",
        base + f"/api/team/folders/{folder}/subfolders", 404, headers=TEAM,
        json={"name": f"Group denied child {ctx['label']}", "color": "#3277bb"},
    )


def _check_folders(ctx):
    base = ctx["base"]
    sessions = ctx["sessions"]
    records = ctx["records"]
    contributor = sessions["contributor"]
    contributor_id = records["contributor"]["id"]
    details = sessions["details"]
    details_id = records["details"]["id"]
    viewer_id = records["viewer"]["id"]
    label = ctx["label"]

    root = _folder(ctx, f"Governance root {label}")
    child = _folder(ctx, f"Governance child {label}", root)
    outside = _folder(ctx, f"Governance outside {label}")
    first = _upload_operator(ctx, f"Governance folder first {label}")
    second = _upload_operator(ctx, f"Governance folder second {label}")
    third = _upload_operator(ctx, f"Governance folder third {label}")
    fourth = _upload_operator(ctx, f"Governance folder fourth {label}")
    _place(ctx, [first], root)
    _place(ctx, [second], child)
    _place(ctx, [third], outside)

    _set_folder_grant(
        ctx, contributor_id, root,
        {"permission": "view", "capabilities": ["details", "folders"]},
    )
    library = _json(_call(
        contributor, "GET", base + "/api/team/library", headers=TEAM,
    ))
    works = {item["id"]: item for item in library["works"]}
    assert works[first]["managed_folder"] == root
    assert works[second]["managed_folder"] == child
    assert third not in works and fourth not in works
    folders = {item["id"]: item for item in library["folders"]}
    assert folders[root]["can_delete"] is False
    assert folders[child]["can_delete"] is True
    assert outside not in folders

    _call(
        contributor, "POST", base + f"/api/team/folders/{root}/subfolders", 201,
        headers=TEAM, json={"name": f"Member child {label}", "color": "#3277bb"},
    )
    _call(
        contributor, "PUT", base + f"/api/team/folders/{child}/details",
        headers=TEAM, json={"name": f"Renamed child {label}", "color": "#3277bb"},
    )
    _call(
        contributor, "PUT", base + f"/api/team/folders/{root}/details",
        headers=TEAM, json={"name": f"Renamed root {label}", "color": "#3266aa"},
    )
    _call(
        contributor, "POST", base + f"/api/team/folders/{outside}/subfolders", 404,
        headers=TEAM, json={"name": f"Outside child {label}", "color": "#3277bb"},
    )
    _call(
        contributor, "PUT", base + f"/api/team/folders/{outside}/details", 404,
        headers=TEAM, json={"name": f"Outside rename {label}", "color": "#3277bb"},
    )

    move = base + "/api/team/folders/placement"
    _call(
        contributor, "PUT", move, 204, headers=TEAM,
        json={"works": [first], "folder": child},
    )
    _call(
        contributor, "PUT", move, 204, headers=TEAM,
        json={"works": [second], "folder": root},
    )
    _call(
        contributor, "PUT", move, 404, headers=TEAM,
        json={"works": [third], "folder": root},
    )
    _call(
        contributor, "PUT", move, 404, headers=TEAM,
        json={"works": [fourth], "folder": root},
    )
    _call(
        contributor, "PUT", move, 404, headers=TEAM,
        json={"works": [first], "folder": outside},
    )

    deleted = _json(_call(
        contributor, "POST", base + "/api/team/folders/recently-deleted", 202,
        headers=TEAM, json={"kind": "work", "items": [second]},
    ), 202)
    assert deleted["queued"] == 1
    _call(
        contributor, "POST", base + "/api/team/folders/recently-deleted", 404,
        headers=TEAM, json={"kind": "work", "items": [third]},
    )
    temporary = _json(_call(
        contributor, "POST", base + f"/api/team/folders/{root}/subfolders", 201,
        headers=TEAM, json={"name": f"Temporary child {label}", "color": "#3277bb"},
    ), 201)["id"]
    folder_deleted = _json(_call(
        contributor, "POST", base + "/api/team/folders/recently-deleted", 202,
        headers=TEAM, json={"kind": "folder", "items": [temporary]},
    ), 202)
    assert folder_deleted["queued"] == 1
    _call(
        contributor, "POST", base + "/api/team/folders/recently-deleted", 404,
        headers=TEAM, json={"kind": "folder", "items": [root]},
    )

    _set_folder_grant(
        ctx, details_id, root, {"permission": "view", "capabilities": ["details"]},
    )
    details_library = _json(_call(
        details, "GET", base + "/api/team/library", headers=TEAM,
    ))
    details_works = {item["id"]: item for item in details_library["works"]}
    assert first in details_works and details_works[first]["managed_folder"] is None
    assert details_library["folders"] == []
    _call(
        details, "POST", base + f"/api/team/folders/{root}/subfolders", 404,
        headers=TEAM, json={"name": f"Denied child {label}", "color": "#3277bb"},
    )
    _call(
        details, "PUT", move, 404, headers=TEAM,
        json={"works": [first], "folder": root},
    )
    _call(details, "GET", base + f"/api/library/folders/{root}/privacy", 404, headers=TEAM)
    _call(
        details, "PUT", base + f"/api/library/folders/{root}/privacy", 404,
        headers=TEAM,
        json={"enabled": True, "visibility": "private", "embed": "disabled"},
    )
    _call(
        details, "PUT", base + f"/api/library/work/{first}/details",
        headers=TEAM, json=_work_details_body("Installed inherited details edit"),
    )
    _call(
        details, "GET", base + f"/api/library/work/{first}/timeline", 404, headers=TEAM,
    )
    _call(
        details, "PUT", base + f"/api/library/work/{first}/privacy", 404,
        headers=TEAM, json={"visibility": "unlisted", "embed": "anywhere"},
    )

    folder_privacy = _json(_call(
        contributor, "GET", base + f"/api/library/folders/{root}/privacy", headers=TEAM,
    ))
    assert folder_privacy["enabled"] is False
    _call(
        contributor, "PUT", base + f"/api/library/folders/{root}/privacy", 403,
        headers=TEAM,
        json={"enabled": True, "visibility": "private", "embed": "disabled"},
    )
    _set_folder_grant(
        ctx, contributor_id, root,
        {"permission": "view", "capabilities": ["details", "folders", "publish"]},
    )
    saved_privacy = _json(_call(
        contributor, "PUT", base + f"/api/library/folders/{root}/privacy",
        headers=TEAM,
        json={"enabled": True, "visibility": "private", "embed": "disabled"},
    ))
    assert saved_privacy["enabled"] is True
    _call(
        contributor, "GET", base + f"/api/library/folders/{outside}/privacy", 404,
        headers=TEAM,
    )
    _call(
        contributor, "PUT", base + f"/api/library/folders/{outside}/privacy", 404,
        headers=TEAM,
        json={"enabled": True, "visibility": "private", "embed": "disabled"},
    )

    viewer_manage = _set_folder_grant(
        ctx, viewer_id, root, {"permission": "manage"}, status=400,
    )
    assert "Only contributors or administrators can manage folders." in viewer_manage.text
    viewer_explicit = _set_folder_grant(
        ctx, viewer_id, root, {"permission": "view", "capabilities": ["folders"]},
        status=400,
    )
    assert "Viewers can only be granted comment access." in viewer_explicit.text
    viewer_legacy_edit = _set_folder_grant(
        ctx, viewer_id, root, {"permission": "edit"}, status=400,
    )
    assert "Viewers can only be granted comment access." in viewer_legacy_edit.text

    group = _json(_call(
        sessions["admin"], "POST", base + "/api/team/groups", 201, headers=TEAM,
        json={
            "name": f"Governance outside folder group {label}",
            "members": [details_id],
            "folders": [outside],
            "folder_capabilities": {outside: ["details", "folders"]},
        },
    ), 201, "outside folder group")
    ctx["groups"].append((group["id"], group["revision"]))
    _call(
        details, "POST", base + f"/api/team/folders/{outside}/subfolders", 201,
        headers=TEAM, json={"name": f"Group managed child {label}", "color": "#3277bb"},
    )
    _call(
        sessions["admin"], "DELETE", base + "/api/team/groups/" + group["id"], 204,
        headers=TEAM, json={"revision": group["revision"]},
    )
    ctx["groups"].remove((group["id"], group["revision"]))


def _check_sharing(ctx):
    base = ctx["base"]
    sessions = ctx["sessions"]
    records = ctx["records"]
    label = ctx["label"]
    contributor = sessions["contributor"]
    contributor_id = records["contributor"]["id"]
    admin = sessions["admin"]
    plus = sessions["plus"]
    plus_id = records["plus"]["id"]

    root = _folder(ctx, f"Governance scoped root {label}")
    child = _folder(ctx, f"Governance scoped child {label}", root)
    other = _folder(ctx, f"Governance scoped other {label}")
    first = _upload_operator(ctx, f"Governance scoped first {label}")
    second = _upload_operator(ctx, f"Governance scoped second {label}")
    third = _upload_operator(ctx, f"Governance scoped third {label}")
    plus_work = _upload_operator(ctx, f"Governance scoped plus {label}")
    _place(ctx, [first], root)
    _place(ctx, [second], child)
    _place(ctx, [third], other)
    _place(ctx, [plus_work], child)

    open_rule = _open_rule()
    current = _json(_call(
        requests, "GET", base + "/api/team/sharing-policy", headers=ctx["auth"],
    ))
    for bad_rules in (
        {"admin": open_rule},
        {"admin": open_rule, "contributor": open_rule, "guest": open_rule},
        {"admin": open_rule, "contributor": _rule(["unlisted"])},
        {"admin": _rule(["private"]), "contributor": _rule(["private", "public"])},
    ):
        _call(
            requests, "PUT", base + "/api/team/sharing-policy", 400,
            headers=ctx["operator_headers"],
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
        _call(
            requests, "PUT", base + "/api/team/sharing-policy", 400,
            headers=ctx["operator_headers"],
            json={
                "revision": current["revision"],
                "rules": {"admin": open_rule, "contributor": open_rule},
                "scopes": bad_scopes,
            },
        )
    unchanged = _json(_call(
        requests, "GET", base + "/api/team/sharing-policy", headers=ctx["auth"],
    ))
    assert unchanged["revision"] == current["revision"]
    assert "scopes" not in unchanged

    scopes = {
        root: {"contributor": _rule(["private", "unlisted"])},
        child: {
            "contributor_plus": _rule(["private", "unlisted"]),
            "viewer": _rule(["private"], domains=False, outbound=False, file_links=False),
        },
        other: {"contributor": _rule(["private", "public"])},
    }
    saved = _json(_set_policy(
        ctx, {"admin": open_rule, "contributor": open_rule}, scopes=scopes,
    ))
    assert saved["withdrawn"] == 0
    assert saved["scopes"] == scopes
    policy = _json(_call(
        requests, "GET", base + "/api/team/sharing-policy", headers=ctx["auth"],
    ))
    assert policy["scopes"] == scopes
    assert {item["id"] for item in policy["folders"]} >= {root, child, other}

    preserved = _json(_call(
        requests, "PUT", base + "/api/team/sharing-policy", headers=ctx["operator_headers"],
        json={"revision": policy["revision"], "rules": policy["rules"]},
    ))
    assert preserved["scopes"] == scopes

    for uid in (first, second, third):
        _set_work_grant(
            ctx, contributor_id, uid,
            {"permission": "view", "capabilities": ["publish"]},
        )
    _call(
        contributor, "PUT", base + f"/api/library/work/{first}/privacy",
        headers=TEAM, json={"visibility": "unlisted", "embed": "anywhere"},
    )
    denied = _call(
        contributor, "PUT", base + f"/api/library/work/{first}/privacy", 403,
        headers=TEAM, json={"visibility": "public", "embed": "anywhere"},
    )
    assert "This visibility is restricted by the workspace sharing policy." in denied.text
    _call(
        contributor, "PUT", base + f"/api/library/work/{second}/privacy", 403,
        headers=TEAM, json={"visibility": "public", "embed": "anywhere"},
    )
    _call(
        contributor, "PUT", base + f"/api/library/work/{third}/privacy",
        headers=TEAM, json={"visibility": "public", "embed": "anywhere"},
    )

    _set_work_grant(
        ctx, plus_id, plus_work, {"permission": "view", "capabilities": ["publish"]},
    )
    _call(
        plus, "PUT", base + f"/api/library/work/{plus_work}/privacy", 403,
        headers=TEAM, json={"visibility": "public", "embed": "anywhere"},
    )
    _call(
        plus, "PUT", base + f"/api/library/work/{plus_work}/privacy",
        headers=TEAM, json={"visibility": "unlisted", "embed": "anywhere"},
    )
    _call(
        requests, "PUT", base + f"/api/library/work/{plus_work}/privacy",
        headers=ctx["operator_headers"],
        json={"visibility": "private", "embed": "disabled"},
    )

    narrower = {
        root: {"contributor": _rule(["private"])},
        child: scopes[child],
        other: scopes[other],
    }
    narrowed = _json(_set_policy(
        ctx, {"admin": open_rule, "contributor": open_rule}, scopes=narrower,
    ))
    assert narrowed["withdrawn"] == 1
    stored = _json(_call(
        requests, "GET", base + f"/api/library/work/{first}/privacy",
        headers=ctx["auth"],
    ))
    assert stored["visibility"] == "private"
    assert any(
        event["action"] == "sharing_policy_changed"
        and "videos moved to Private" in (event["detail"] or "")
        for event in _workspace_audit(ctx)
    )

    org_state = _org_state(ctx)
    revision = org_state["policy"]["revision"]
    org_rules = {
        "admin": open_rule,
        "contributor": _rule(
            ["private", "unlisted"], domains=False, outbound=False, file_links=False,
        ),
    }
    org_scopes = {
        "path:/" + quote(f"Governance scoped root {label}", safe=""): {
            "contributor": _rule(
                ["private"], domains=False, outbound=False, file_links=False,
            ),
        },
    }
    ai_cap = {
        "disabled_features": ["caption", "translation"],
        "result_limit": 1,
        "viewer_questions": False,
    }
    for bad_ai, message in (
        (
            {"disabled_features": ["not-real"]},
            "Choose listed AI workflows for the organization policy.",
        ),
        (
            {"result_limit": -1},
            "Enter an organization AI result limit between 0 and 1,000,000, or leave it blank.",
        ),
        (
            {"viewer_questions": "yes"},
            "Choose whether organization viewers can ask video questions.",
        ),
    ):
        response = _call(
            requests, "POST", base + "/desktop/api/organization/policy", 400,
            headers=ctx["desktop_headers"],
            json={"enabled": True, "revision": revision, "rules": org_rules, "ai": bad_ai},
        )
        assert message in response.text
    bad_role = _call(
        requests, "POST", base + "/desktop/api/organization/policy", 400,
        headers=ctx["desktop_headers"],
        json={"enabled": True, "revision": revision, "rules": {"owner": open_rule}},
    )
    assert bad_role.status_code == 400
    assert _org_state(ctx)["policy"]["revision"] == revision

    _set_policy(
        ctx, {"admin": open_rule, "contributor": open_rule},
        scopes={root: {"contributor": _rule(MODES)}},
    )
    _call(
        requests, "PUT", base + f"/api/library/work/{third}/privacy",
        headers=ctx["operator_headers"],
        json={"visibility": "private", "embed": "disabled"},
    )
    published = _json(_call(
        requests, "POST", base + "/desktop/api/organization/policy",
        headers=ctx["desktop_headers"],
        json={
            "enabled": True,
            "revision": revision,
            "rules": org_rules,
            "scopes": org_scopes,
            "ai": ai_cap,
        },
    ), 200, "organization policy publish")
    policy_payload = published["policy"]
    assert policy_payload["decision"] == "pending"
    accepted = _json(_call(
        requests, "POST", base + "/api/team/organization-policy/accept",
        headers=ctx["operator_headers"],
        json={"revision": policy_payload["revision"]},
    ))
    assert accepted["decision"] == "accepted"
    org_view = _json(_call(
        requests, "GET", base + "/api/team/organization-policy", headers=ctx["auth"],
    ))
    assert org_view["available"] is True and org_view["decision"] == "accepted"

    denied_org = _call(
        contributor, "PUT", base + f"/api/library/work/{third}/privacy", 403,
        headers=TEAM, json={"visibility": "public", "embed": "anywhere"},
    )
    assert "This visibility is restricted by the workspace sharing policy." in denied_org.text
    denied_embed = _call(
        contributor, "PUT", base + f"/api/library/work/{third}/privacy", 403,
        headers=TEAM, json={"visibility": "unlisted", "embed": "anywhere"},
    )
    assert "Changing embed settings is restricted by the workspace sharing policy." in denied_embed.text
    _call(
        contributor, "PUT", base + f"/api/library/work/{third}/privacy",
        headers=TEAM, json={"visibility": "unlisted", "embed": "disabled"},
    )
    _call(
        contributor, "GET", base + f"/api/library/work/{third}/file-links", 403,
        headers=TEAM,
    )
    _call(
        admin, "GET", base + f"/api/library/work/{third}/file-links", headers=TEAM,
    )
    _call(
        admin, "PUT", base + f"/api/library/work/{third}/privacy",
        headers=TEAM, json={"visibility": "public", "embed": "anywhere"},
    )
    managed = _call(
        contributor, "PUT", base + f"/api/library/work/{first}/privacy", 403,
        headers=TEAM, json={"visibility": "unlisted", "embed": "disabled"},
    )
    assert "managed by your workspace administrators" in managed.text

    ai = _json(_call(requests, "GET", base + "/api/team/ai", headers=ctx["auth"]))
    assert ai["usage"]["limit"] == 1
    settings = ai["settings"]
    settings["result_limit"] = 5
    settings["viewer_questions"] = True
    updated_ai = _json(_call(
        requests, "PUT", base + "/api/team/ai", headers=ctx["operator_headers"],
        json={"revision": ai["revision"], "settings": settings},
    ))
    assert updated_ai["usage"]["limit"] == 1
    caption = _json(_call(
        requests, "GET", base + f"/api/library/work/{first}/caption-jobs",
        headers=ctx["auth"],
    ))
    assert caption["available"] is False
    assert caption["restrictions"]["caption"] == "This workflow is disabled by your organization policy."
    caption_denied = _call(
        requests, "POST", base + f"/api/library/work/{first}/caption-jobs", 403,
        headers=ctx["auth"], json={"version": _version(ctx["home"], first)},
    )
    assert "This workflow is disabled by your organization policy." in caption_denied.text

    _call(
        requests, "POST", base + "/desktop/api/organization/policy", 200,
        headers=ctx["desktop_headers"],
        json={"enabled": False, "revision": policy_payload["revision"]},
    )
    withdrawn_org = _json(_call(
        requests, "GET", base + "/api/team/organization-policy", headers=ctx["auth"],
    ))
    assert withdrawn_org["available"] is False
    assert _json(_call(
        requests, "GET", base + "/api/team/ai", headers=ctx["auth"],
    ))["usage"]["limit"] == 5
    _call(
        contributor, "PUT", base + f"/api/library/work/{third}/privacy",
        headers=TEAM, json={"visibility": "public", "embed": "anywhere"},
    )
    _call(
        contributor, "GET", base + f"/api/library/work/{third}/file-links",
        headers=TEAM,
    )


def _check_organization_membership(ctx):
    base = ctx["base"]
    label = ctx["label"]
    workspace_id = ctx["workspace_id"]
    org_id = ctx["org_id"]
    organization_headers = ctx["desktop_headers"]
    member_name = f"Governance organization member {label}"
    login = "gov" + label

    invited = _json(_call(
        requests, "POST", base + "/desktop/api/organization/members", 201,
        headers=organization_headers, json={"name": member_name},
    ), 201, "organization invite")
    member_id = invited["member"]["id"]
    ctx["organization_member_id"] = member_id
    token = invited["path"].split("#", 1)[1]
    claimed = _json(_call(
        requests, "POST", base + "/api/organization/join",
        json={
            "token": token,
            "name": member_name,
            "login": login,
            "password": ORGANIZATION_PASSWORD,
        },
    ), 200, "organization claim")
    assert claimed["member"]["id"] == member_id

    unlinked = _call(
        requests, "POST",
        base + f"/desktop/api/organization/members/{member_id}/workspace-role", 409,
        headers=organization_headers,
        json={"workspace": workspace_id, "role": "viewer"},
    )
    assert "before changing its role." in unlinked.text, unlinked.text

    org_session = requests.Session()
    signed_in = _json(_call(
        org_session, "POST", base + "/api/organization/session",
        headers={"X-CuePorch-Organization": "1"},
        json={"login": login, "password": ORGANIZATION_PASSWORD},
    ))
    assert signed_in["member"]["id"] == member_id

    link_email = f"gov-link-{label}@example.test"
    invitation = _json(_call(
        requests, "POST", base + "/api/team/invitations", 201,
        headers=ctx["operator_headers"],
        json={"email": link_email, "role": "viewer", "send_email": False},
    ), 201, "link account invitation")
    member_session = requests.Session()
    link_account = _json(_call(
        member_session, "POST", base + "/api/team/join", 201, headers=TEAM_MUTATION,
        json={
            "invitation": invitation["path"].split("#", 1)[1],
            "name": f"Governance link account {label}",
            "password": TEAM_PASSWORD,
        },
    ), 201, "link account join")["id"]
    ctx["created_members"].append(link_account)
    assert _json(_call(
        member_session, "GET", base + "/api/team/account", headers=TEAM,
    ))["role"] == "viewer"
    for cookie in org_session.cookies:
        member_session.cookies.set(cookie.name, cookie.value)

    link_state = _json(_call(
        member_session, "GET", base + "/api/team/organization-link", headers=TEAM,
    ))
    if not link_state["workspace"]["enrolled"]:
        _call(
            requests, "POST", base + "/desktop/api/organization/workspaces",
            headers=organization_headers,
        )
        link_state = _json(_call(
            member_session, "GET", base + "/api/team/organization-link", headers=TEAM,
        ))
    assert link_state["workspace"]["enrolled"] is True
    assert link_state["workspace"]["id"] == workspace_id
    assert link_state["member"]["id"] == member_id
    proposed = _json(_call(
        member_session, "POST", base + "/api/team/organization-link", 201,
        headers=TEAM,
        json={
            "revision": link_state["workspace"]["revision"],
            "confirm": True,
        },
    ), 201, "organization link proposal")
    link = proposed["link"]
    assert link["state"] == "proposed"
    approved = _json(_call(
        ctx["sessions"]["owner"], "POST",
        base + f"/api/team/organization-links/{link['id']}/approve",
        headers=TEAM, json={"revision": link["revision"], "confirm": True},
    ), 200, "organization link approval")
    assert approved["link"]["state"] == "active"

    state = _org_state(ctx)
    account = _workspace_account(state, member_id, link_account)
    assert account is not None
    assert account["workspace"] == workspace_id
    assert account["role"] == "viewer"
    assert account["available"] is True and account["suspended"] is False

    changed = _json(_call(
        requests, "POST",
        base + f"/desktop/api/organization/members/{member_id}/workspace-role",
        headers=organization_headers,
        json={"workspace": workspace_id, "role": "contributor"},
    ), 200, "workspace role change")
    account = _workspace_account(changed, member_id, link_account)
    assert account is not None and account["role"] == "contributor"
    assert any(
        event["action"] == "workspace_role_changed"
        and event["workspace"] == workspace_id
        and f"member:{member_id}:account:{link_account}:viewer->contributor"
        in (event["detail"] or "")
        for event in changed["events"]
    )
    member_account = _json(_call(
        member_session, "GET", base + "/api/team/account", headers=TEAM,
    ))
    assert member_account["role"] == "contributor"
    assert member_account["role_capabilities"] == ROLE_CAPABILITIES["contributor"]
    assert any(
        event["action"] == "organization_role_changed"
        and event["subject"] == link_account
        and event["detail"] == "viewer -> contributor"
        for event in _workspace_audit(ctx)
    )

    for body, status, message in (
        (
            {"workspace": workspace_id, "role": "owner"},
            400,
            "Choose Administrator, Contributor Plus, Contributor or Viewer.",
        ),
        (
            {"workspace": "not-an-id", "role": "viewer"},
            400,
            "Choose an enrolled workspace.",
        ),
        (
            {"workspace": uuid4().hex, "role": "viewer"},
            409,
            "Enroll the destination workspace first.",
        ),
    ):
        response = _call(
            requests, "POST",
            base + f"/desktop/api/organization/members/{member_id}/workspace-role",
            status, headers=organization_headers, json=body,
        )
        assert message in response.text

    invalid_suspend = _call(
        requests, "POST",
        base + f"/desktop/api/organization/members/{member_id}/suspend", 400,
        headers=organization_headers, json={"propagate": "yes"},
    )
    assert "Choose whether to apply this change to linked workspace accounts." in invalid_suspend.text
    assert _org_member(_org_state(ctx), member_id)["state"] == "active"

    suspended = _json(_call(
        requests, "POST",
        base + f"/desktop/api/organization/members/{member_id}/suspend",
        headers=organization_headers, json={"propagate": True},
    ), 200, "organization suspend")
    propagation = {
        item["workspace"]: item for item in suspended["propagation"]
    }
    assert propagation[workspace_id]["status"] == "updated"
    assert _org_member(suspended, member_id)["state"] == "suspended"
    assert _workspace_account(suspended, member_id, link_account) is None
    _call(member_session, "GET", base + "/api/team/account", 401, headers=TEAM)
    _call(
        requests.Session(), "POST", base + "/api/team/session", 401,
        headers=TEAM_MUTATION,
        json={"email": link_email, "password": TEAM_PASSWORD},
    )
    with closing(sqlite3.connect(ctx["home"] / "institution.sqlite")) as con:
        row = con.execute(
            "SELECT reason FROM team_member_suspension WHERE member=?",
            (link_account,),
        ).fetchone()
    assert row is not None and row[0] == "organization:" + org_id
    events = suspended["events"]
    assert any(event["action"] == "member_suspended" for event in events)
    assert any(
        event["action"] == "workspace_member_suspended"
        and event["workspace"] == workspace_id for event in events
    )
    assert any(
        event["action"] == "organization_member_suspended"
        and event["subject"] == link_account
        and event["detail"] == org_id
        for event in _workspace_audit(ctx)
    )

    reactivated = _json(_call(
        requests, "POST",
        base + f"/desktop/api/organization/members/{member_id}/reactivate",
        headers=organization_headers, json={"propagate": True},
    ), 200, "organization reactivate")
    propagation = {
        item["workspace"]: item for item in reactivated["propagation"]
    }
    assert propagation[workspace_id]["status"] == "updated"
    assert _org_member(reactivated, member_id)["state"] == "active"
    assert _workspace_account(reactivated, member_id, link_account) is None
    with closing(sqlite3.connect(ctx["home"] / "institution.sqlite")) as con:
        row = con.execute(
            "SELECT reason FROM team_member_suspension WHERE member=?",
            (link_account,),
        ).fetchone()
    assert row is None
    events = reactivated["events"]
    assert any(event["action"] == "member_reactivated" for event in events)
    assert any(
        event["action"] == "workspace_member_reactivated"
        and event["workspace"] == workspace_id for event in events
    )
    assert any(
        event["action"] == "organization_member_reactivated"
        and event["subject"] == link_account
        and event["detail"] == org_id
        for event in _workspace_audit(ctx)
    )
    reactivated_session = requests.Session()
    signed_in = _json(_call(
        reactivated_session, "POST", base + "/api/team/session", 200,
        headers=TEAM_MUTATION,
        json={"email": link_email, "password": TEAM_PASSWORD},
    ))
    assert signed_in["role"] == "contributor"
    assert _json(_call(
        reactivated_session, "GET", base + "/api/team/account", headers=TEAM,
    ))["role"] == "contributor"

    removed = _json(_call(
        requests, "DELETE", base + f"/desktop/api/organization/members/{member_id}",
        headers=organization_headers, json={"propagate": True},
    ), 200, "organization member removal")
    propagation = {
        item["workspace"]: item for item in removed["propagation"]
    }
    assert propagation[workspace_id]["status"] == "updated"
    assert _workspace_account(removed, member_id, link_account) is None
    assert all(item["id"] != member_id for item in removed["members"])
    _call(reactivated_session, "GET", base + "/api/team/account", 401, headers=TEAM)
    _call(
        requests.Session(), "POST", base + "/api/team/session", 401,
        headers=TEAM_MUTATION,
        json={"email": link_email, "password": TEAM_PASSWORD},
    )
    with closing(sqlite3.connect(ctx["home"] / "institution.sqlite")) as con:
        row = con.execute(
            "SELECT removed FROM team_member WHERE id=?",
            (link_account,),
        ).fetchone()
    assert row is not None and row[0] is not None
    events = removed["events"]
    assert any(event["action"] == "member_removed" for event in events)
    assert any(
        event["action"] == "workspace_member_removed"
        and event["workspace"] == workspace_id for event in events
    )
    assert any(
        event["action"] == "organization_member_removed"
        and event["subject"] == link_account
        and event["detail"] == org_id
        for event in _workspace_audit(ctx)
    )
    ctx["organization_member_removed"] = True


def _cleanup(ctx):
    base = ctx["base"]
    if not ctx["organization_member_removed"] and ctx.get("organization_member_id"):
        try:
            state = _org_state(ctx)
            member = next((
                item for item in state.get("members", [])
                if item["id"] == ctx["organization_member_id"]
            ), None)
            if member is not None:
                requests.delete(
                    base + f"/desktop/api/organization/members/{member['id']}",
                    headers=ctx["desktop_headers"], json={"propagate": True}, timeout=60,
                )
        except Exception:
            pass

    try:
        current = _json(_call(
            requests, "GET", base + "/api/team/sharing-policy", headers=ctx["auth"],
        ))
        _call(
            requests, "PUT", base + "/api/team/sharing-policy",
            headers=ctx["operator_headers"],
            json={
                "revision": current["revision"],
                "rules": ctx["original_policy"]["rules"],
                "scopes": ctx["original_scopes"],
            },
        )
    except Exception:
        pass

    try:
        current = _json(_call(
            requests, "GET", base + "/api/team/ai", headers=ctx["auth"],
        ))
        _call(
            requests, "PUT", base + "/api/team/ai",
            headers=ctx["operator_headers"],
            json={"revision": current["revision"], "settings": ctx["original_ai_settings"]},
        )
    except Exception:
        pass

    try:
        if ctx["original_owner"]:
            roster = _json(_call(
                requests, "GET", base + "/api/team/members", headers=ctx["auth"],
            ))
            current_owner = roster["ownership"]["owner"]
            if current_owner != ctx["original_owner"]:
                _call(
                    requests, "PUT", base + "/api/team/owner/" + ctx["original_owner"],
                    204, headers=ctx["operator_headers"],
                    json={"previous": current_owner},
                )
    except Exception:
        pass

    try:
        groups = _json(_call(
            requests, "GET", base + "/api/team/groups", headers=ctx["auth"],
        ))["groups"]
        revisions = {item["id"]: item["revision"] for item in groups}
        for group_id, revision in list(ctx["groups"]):
            _call(
                requests, "DELETE", base + "/api/team/groups/" + group_id, 204,
                headers=ctx["operator_headers"],
                json={"revision": revisions.get(group_id, revision)},
            )
    except Exception:
        pass

    try:
        roster = _json(_call(
            requests, "GET", base + "/api/team/members", headers=ctx["auth"],
        ))
        current_owner = roster["ownership"]["owner"]
        active = {
            item["id"] for item in roster["members"] if item["removed"] is None
        }
        for member_id in ctx["created_members"]:
            if member_id not in active or member_id == current_owner:
                continue
            _call(
                requests, "DELETE", base + "/api/team/members/" + member_id, 204,
                headers=ctx["operator_headers"], json={},
            )
    except Exception:
        pass

    prior = ctx.get("prior_org_policy")
    if prior and (prior.get("enabled") or prior.get("revision")):
        try:
            current = _org_state(ctx)["policy"]
            restored = _json(_call(
                requests, "POST", base + "/desktop/api/organization/policy", 200,
                headers=ctx["desktop_headers"],
                json={
                    "enabled": bool(prior.get("enabled")),
                    "revision": current["revision"],
                    "rules": prior["rules"],
                    "scopes": prior.get("scopes", {}),
                    "ai": prior.get("ai", {}),
                },
            ))["policy"]
            if prior.get("enabled") and prior.get("decision") == "accepted":
                _call(
                    requests, "POST", base + "/api/team/organization-policy/accept",
                    headers=ctx["operator_headers"],
                    json={"revision": restored["revision"]},
                )
        except Exception:
            pass


def check_governance_matrix(page, browser, base, auth, replacement, home=None, desktop=None):
    """Run the installed team and organization governance matrix deterministically."""
    if home is None:
        raise ValueError("home is required for the installed governance matrix")
    home = Path(home)
    replacement = Path(replacement)
    if desktop is None:
        desktop = json.loads(
            (home / "desktop-session.json").read_text(encoding="utf8")
        )["url"]
    label = uuid4().hex[:8]
    original_policy = _json(_call(
        requests, "GET", base + "/api/team/sharing-policy", headers=auth,
    ))
    original_ai = _json(_call(requests, "GET", base + "/api/team/ai", headers=auth))
    roster = _json(_call(requests, "GET", base + "/api/team/members", headers=auth))
    ctx = {
        "base": base,
        "auth": auth,
        "operator_headers": auth | {"X-CuePorch-Team": "1"},
        "desktop_headers": {
            "Authorization": "Bearer " + desktop.split("#", 1)[1],
            "X-CuePorch-Operator": auth["Authorization"].removeprefix("Bearer "),
        },
        "replacement": replacement,
        "home": home,
        "label": label,
        "original_owner": roster["ownership"]["owner"],
        "original_policy": original_policy,
        "original_scopes": original_policy.get("scopes") or {},
        "original_ai_settings": original_ai["settings"],
        "sessions": {},
        "records": {},
        "created_members": [],
        "groups": [],
        "organization_member_id": None,
        "organization_member_removed": False,
        "prior_org_policy": None,
    }

    try:
        state = _org_state(ctx)
        if state.get("organization") is None:
            state = _json(_call(
                requests, "POST", base + "/desktop/api/organization", 201,
                headers=ctx["desktop_headers"],
                json={"name": f"Governance organization {label}"},
            ), 201, "organization create")
        else:
            ctx["prior_org_policy"] = state.get("policy")
            if not state["current"]["enrolled"]:
                _call(
                    requests, "POST", base + "/desktop/api/organization/workspaces",
                    headers=ctx["desktop_headers"],
                )
                state = _org_state(ctx)
            prior = ctx["prior_org_policy"]
            if prior and prior.get("enabled"):
                _call(
                    requests, "POST", base + "/desktop/api/organization/policy", 200,
                    headers=ctx["desktop_headers"],
                    json={"enabled": False, "revision": prior["revision"]},
                )
                state = _org_state(ctx)
        ctx["org_id"] = state["organization"]["id"]
        ctx["workspace_id"] = state["current"]["workspace"]
        assert ctx["workspace_id"]

        _invite_and_join(ctx, "owner", "admin", owner=True)
        _invite_and_join(ctx, "admin", "admin")
        _invite_and_join(ctx, "plus", "contributor_plus")
        _invite_and_join(ctx, "contributor", "contributor")
        _invite_and_join(ctx, "viewer", "viewer")
        _invite_and_join(ctx, "details", "contributor")

        _check_role_matrix(ctx)
        _check_folders(ctx)
        _check_sharing(ctx)
        _check_organization_membership(ctx)
    finally:
        _cleanup(ctx)

    return {
        "role_capabilities_checked": len(ROLE_CAPABILITIES),
        "legacy_grants": True,
        "folder_management": True,
        "folder_inheritance": True,
        "scoped_sharing": True,
        "organization_policy": True,
        "organization_membership_propagation": True,
    }
