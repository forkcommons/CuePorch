"""Unified preset lifecycle across embed, watch, theme, registration, review and upload."""

import base64
import hashlib
import io
import json
import secrets
import sqlite3
import threading
import time
import uuid
from contextlib import ExitStack, closing, contextmanager, nullcontext
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

from PIL import Image
import pytest
from werkzeug.security import check_password_hash

import creator_private_mode
import event_series_pages
import event_program
import group_protected
import institution
import library_appearance
import library_events
import library_file_links
import library_interactivity
import library_registration
import library_showcases
import review_settings
import unified_presets
import vimeo_privacy
from werkzeug.exceptions import HTTPException
from export_institution import export
from installed_brand_kits import FIXTURE_FONT
from installed_editing import fixture


LOGIN_HEADERS = {"X-CuePorch-Team": "1"}
PUBLIC = {"visibility": "public", "embed": "anywhere", "domains": [], "download": False}
TEAM_PASSWORD = "Testing idle team session policy 2026"


@pytest.fixture
def workspace(tmp_path, monkeypatch):
    monkeypatch.setenv("CUEPORCH_PUBLIC_URL", "")
    monkeypatch.setattr(institution.library_worker, "start", lambda *args, **kwargs: lambda: None)
    root = tmp_path / "collection"
    (root / "objects").mkdir(parents=True)
    (root / "manifest.json").write_text(
        json.dumps(dict(institution="Station", schema=1, works=[])), encoding="utf-8"
    )
    clip = tmp_path / "clip.mp4"
    fixture(clip)
    operator = secrets.token_urlsafe(32)
    database = tmp_path / "workspace.sqlite"
    with ExitStack() as cleanup:
        app = institution.create_app(root, database, operator, "Station")
        for name, stop in app.extensions.items():
            if name.startswith("stop_") and callable(stop):
                cleanup.callback(stop)
        client = app.test_client()
        auth = {"Authorization": "Bearer " + operator}
        yield SimpleNamespace(
            app=app,
            client=client,
            auth=auth,
            mut=auth | LOGIN_HEADERS,
            root=root,
            db=database,
            tmp=tmp_path,
            clip=clip.read_bytes(),
        )


def png_bytes():
    stream = io.BytesIO()
    Image.new("RGB", (20, 20), "#164e5a").save(stream, "PNG")
    return stream.getvalue()


def upload_logo(ws, content):
    response = ws.client.post(
        "/api/review-logos",
        headers=ws.mut,
        data={"logo": (io.BytesIO(content), "festival.png")},
    )
    assert response.status_code == 201, response.get_data(as_text=True)
    assert response.get_json()["logo"] == hashlib.sha256(content).hexdigest()
    return response.get_json()["logo"]


def create_folder(ws, name, parent=None):
    response = ws.client.post(
        "/api/library/folders",
        headers=ws.mut,
        json={"name": name, "color": "#38628f", "parent": parent},
    )
    assert response.status_code == 201, response.get_data(as_text=True)
    return response.get_json()["id"]


def upload_video(ws, name, folder="", privacy=PUBLIC):
    data = {
        "file": (io.BytesIO(ws.clip), name + ".mp4"),
        "upload_id": str(uuid.uuid4()),
        "folder": folder,
    }
    if privacy is not None:
        data["privacy"] = json.dumps(privacy)
    response = ws.client.post("/api/library/uploads", headers=ws.mut, data=data)
    assert response.status_code == 201, response.get_data(as_text=True)
    return response.get_json()["id"]


def assert_no_secrets(text, *secrets_to_check):
    for secret in secrets_to_check:
        if secret:
            assert secret not in text
    assert "password_hash" not in text


def invite_admin(ws, email):
    invitation = ws.client.post(
        "/api/team/invitations", headers=ws.mut,
        json={"email": email, "role": "admin"},
    )
    assert invitation.status_code == 201, invitation.get_data(as_text=True)
    admin = ws.app.test_client()
    joined = admin.post(
        "/api/team/join", headers=LOGIN_HEADERS,
        json={
            "invitation": invitation.get_json()["path"].split("#", 1)[1],
            "name": "Preset administrator",
            "password": "Testing preset ownership boundaries",
        },
    )
    assert joined.status_code == 201, joined.get_data(as_text=True)
    return admin, LOGIN_HEADERS | {"Authorization": "Bearer team-session"}


def join_admin_member(ws, email, name):
    invitation = ws.client.post(
        "/api/team/invitations", headers=ws.mut,
        json={"email": email, "role": "admin"},
    )
    assert invitation.status_code == 201, invitation.get_data(as_text=True)
    client = ws.app.test_client()
    joined = client.post(
        "/api/team/join", headers=LOGIN_HEADERS,
        json={
            "invitation": invitation.get_json()["path"].split("#", 1)[1],
            "name": name,
            "password": TEAM_PASSWORD,
        },
    )
    assert joined.status_code == 201, joined.get_data(as_text=True)
    return client, joined.get_json()


def idle_team_sessions(ws):
    owner_joined = join_admin_member(ws, "idle-owner@example.test", "Idle owner")[1]
    join_admin_member(ws, "idle-admin@example.test", "Idle administrator")
    promoted = ws.client.put(
        f"/api/team/owner/{owner_joined['id']}", headers=ws.mut,
        json={"previous": None},
    )
    assert promoted.status_code == 204, promoted.get_data(as_text=True)
    policy = ws.client.get("/api/team/session-policy", headers=ws.auth)
    assert policy.status_code == 200, policy.get_data(as_text=True)
    configured = ws.client.put("/api/team/session-policy", headers=ws.mut, json={
        "revision": policy.get_json()["revision"], "mode": "idle",
        "duration": 1, "unit": "hours",
    })
    assert configured.status_code == 200, configured.get_data(as_text=True)
    sessions = []
    for email, role in (
        ("idle-owner@example.test", "owner"),
        ("idle-admin@example.test", "admin"),
    ):
        client = ws.app.test_client()
        signed_in = client.post(
            "/api/team/session", headers=LOGIN_HEADERS,
            json={"email": email, "password": TEAM_PASSWORD},
        )
        assert signed_in.status_code == 200, signed_in.get_data(as_text=True)
        assert signed_in.get_json()["role"] == role
        sessions.append((client, LOGIN_HEADERS | {"Authorization": "Bearer team-session"}))
    return sessions[0][0], sessions[0][1], sessions[1][0], sessions[1][1]


def team_session_snapshot(ws):
    with closing(sqlite3.connect(ws.db)) as db:
        return db.execute(
            "SELECT token_hash,last_active,expires FROM team_session ORDER BY token_hash"
        ).fetchall()


def workspace_preset_snapshot(ws):
    with closing(sqlite3.connect(ws.db)) as db:
        return (
            db.execute(
                """SELECT id,kind,name,settings,revision,legacy_key,
                          requires_password,created,updated
                   FROM workspace_preset ORDER BY id"""
            ).fetchall(),
            db.execute(
                """SELECT kind,preset_id,password_hash,updated
                   FROM workspace_preset_default ORDER BY kind"""
            ).fetchall(),
            db.execute(
                """SELECT kind,scope,target,preset_id,password_hash,updated
                   FROM workspace_preset_apply ORDER BY kind,scope,target"""
            ).fetchall(),
        )


def lifecycle(ws, kind, base_settings, edit_settings, *, edit_name, password=None,
              create_extra=None, check_effects, check_fallback):
    client = ws.client
    name = kind.title() + " preset"
    created = client.post(
        "/api/presets",
        headers=ws.mut,
        json={"kind": kind, "name": name, "settings": base_settings, **(create_extra or {})},
    )
    assert created.status_code == 201, created.get_data(as_text=True)
    preset = created.get_json()
    uid = preset["id"]
    previous_revision = revision = preset["revision"]
    assert preset["kind"] == kind and preset["name"] == name
    assert preset["workspace_default"] is False
    protected = bool(create_extra and create_extra.get("requires_new_password"))
    assert preset["requires_new_password"] is protected

    stale = client.put(
        "/api/presets/" + uid,
        headers=ws.mut,
        json={"revision": "stale", "name": edit_name, "settings": edit_settings},
    )
    assert stale.status_code == 409
    edited = client.put(
        "/api/presets/" + uid,
        headers=ws.mut,
        json={"revision": revision, "name": edit_name, "settings": edit_settings},
    )
    assert edited.status_code == 200, edited.get_data(as_text=True)
    preset = edited.get_json()
    revision = preset["revision"]
    assert preset["name"] == edit_name and revision != previous_revision

    duplicated = client.post(
        "/api/presets/" + uid + "/duplicate",
        headers=ws.mut,
        json={"revision": revision},
    )
    assert duplicated.status_code == 201, duplicated.get_data(as_text=True)
    duplicate = duplicated.get_json()
    duplicate_id, duplicate_revision = duplicate["id"], duplicate["revision"]
    assert duplicate_id != uid and duplicate["name"] == edit_name + " copy"
    assert duplicate["workspace_default"] is False
    assert duplicate["settings"] == preset["settings"]

    default_body = {"revision": revision}
    if protected:
        denied = client.post("/api/presets/" + uid + "/default", headers=ws.mut, json=default_body)
        assert denied.status_code == 400
        default_body["password"] = password
    defaulted = client.post("/api/presets/" + uid + "/default", headers=ws.mut, json=default_body)
    assert defaulted.status_code == 200, defaulted.get_data(as_text=True)
    preset = defaulted.get_json()
    revision = preset["revision"]
    assert preset["workspace_default"] is True
    assert preset["requires_new_password"] is protected

    apply_body = {"revision": revision}
    if protected:
        apply_body["password"] = password
    for scope, target in (("work", ws.work_item), ("folder", ws.parent_folder)):
        applied = client.post(
            "/api/presets/" + uid + "/apply",
            headers=ws.mut,
            json=apply_body | {"scope": scope, "target": target},
        )
        assert applied.status_code == 200, applied.get_data(as_text=True)
        assert applied.get_json()["applied"] is True

    check_effects(preset, duplicate)

    exported = client.get("/api/presets/" + uid + "/export", headers=ws.auth)
    assert exported.status_code == 200, exported.get_data(as_text=True)
    package = exported.get_json()
    assert package["version"] == 1 and package["kind"] == kind
    record = package["record"]
    assert record["name"] == edit_name
    assert record["requires_new_password"] is protected
    assert record["settings"] == preset["settings"]
    raw = json.dumps(package)
    assert_no_secrets(raw, password)
    expected_assets = {
        "embed": {"logo"} if base_settings.get("logo") else set(),
        "watch": {"logo"} if base_settings.get("logo") else set(),
        "theme": {"logo"} if base_settings.get("logo") else set(),
        "registration": {"logo", "background_image"}
        if base_settings.get("appearance", {}).get("logo") else set(),
        "review": {"logo"} if base_settings.get("logo") else set(),
        "upload": set(),
    }[kind]
    assert set(package["assets"]) == expected_assets
    for field, asset in package["assets"].items():
        assert asset["sha256"] == ws.logo_digest
        assert base64.b64decode(asset["data"]) == ws.logo

    if package["assets"]:
        tampered = json.loads(raw)
        field = next(iter(tampered["assets"]))
        tampered["assets"][field]["data"] = base64.b64encode(b"tampered").decode()
        tampered["record"]["name"] = kind.title() + " tampered"
        rejected = client.post(
            "/api/presets/import", headers=ws.mut, json=tampered | {"replace": False}
        )
        assert rejected.status_code == 400, rejected.get_data(as_text=True)
        assert "checksum" in rejected.get_data(as_text=True)
        names = [row["name"] for row in client.get("/api/presets", headers=ws.auth).get_json()["presets"]]
        assert kind.title() + " tampered" not in names

    if protected:
        renamed = json.loads(raw)
        renamed["record"]["name"] = kind.title() + " imported"
        no_password = client.post(
            "/api/presets/import", headers=ws.mut, json=renamed | {"replace": False}
        )
        assert no_password.status_code == 200, no_password.get_data(as_text=True)
        imported_protected = no_password.get_json()["preset"]
        assert imported_protected["workspace_default"] is False
        assert imported_protected["requires_new_password"] is True

    conflicting = json.loads(raw)
    conflicting["record"]["name"] = edit_name
    conflicting["record"]["settings"] = conflicting_settings(kind, preset["settings"])
    conflict = client.post(
        "/api/presets/import",
        headers=ws.mut,
        json=conflicting | {"replace": False} | ({"password": password} if protected else {}),
    )
    assert conflict.status_code == 409, conflict.get_data(as_text=True)

    imported_package = json.loads(raw)
    imported_name = kind.title() + " imported"
    imported_package["record"]["name"] = imported_name
    imported = client.post(
        "/api/presets/import",
        headers=ws.mut,
        json=imported_package | {"replace": False} | ({"password": password} if protected else {}),
    )
    assert imported.status_code == 200, imported.get_data(as_text=True)
    imported_preset = imported.get_json()["preset"]
    imported_id = imported_preset["id"]
    assert imported_preset["name"] == imported_name and imported_preset["workspace_default"] is False
    assert client.get("/api/presets/" + imported_id, headers=ws.auth).status_code == 200

    current = client.get("/api/presets/" + uid, headers=ws.auth).get_json()
    stale_delete = client.delete(
        "/api/presets/" + uid, headers=ws.mut, json={"revision": "stale"}
    )
    assert stale_delete.status_code == 409
    deleted = client.delete(
        "/api/presets/" + uid, headers=ws.mut, json={"revision": current["revision"]}
    )
    assert deleted.status_code == 204, deleted.get_data(as_text=True)
    assert client.get("/api/presets/" + uid, headers=ws.auth).status_code == 404
    listing = client.get("/api/presets", headers=ws.auth).get_json()
    assert uid not in {row["id"] for row in listing["presets"]}
    assert listing["defaults"].get(kind) != uid
    with closing(sqlite3.connect(ws.db)) as db:
        assert db.execute(
            "SELECT count(*) FROM workspace_preset_apply WHERE preset_id=?", (uid,)
        ).fetchone()[0] == 0

    check_fallback(preset, duplicate)

    for extra_id in (duplicate_id, imported_id):
        latest = client.get("/api/presets/" + extra_id, headers=ws.auth).get_json()
        response = client.delete(
            "/api/presets/" + extra_id, headers=ws.mut, json={"revision": latest["revision"]}
        )
        assert response.status_code == 204


def conflicting_settings(kind, settings):
    values = dict(settings)
    if kind in ("embed", "watch", "theme"):
        values["background"] = "#445566"
    elif kind == "registration":
        values["heading"] = "Conflicting heading"
    elif kind == "review":
        values["dark"] = not values["dark"]
    else:
        values["download"] = not values["download"]
    return values


def assert_embed(payload, background, logo):
    assert payload["settings"]["background"] == background
    assert payload["settings"]["theme"] == "dark"
    assert payload["settings"]["show_title"] is True
    assert payload["settings"]["logo"] == logo


def assert_embed_default(payload):
    assert payload["settings"]["background"] == "#f5f5ee"
    assert payload["settings"]["theme"] == "light"


def test_unified_preset_lifecycle_all_six_kinds(workspace):
    ws = workspace
    ws.logo = png_bytes()
    ws.logo_digest = upload_logo(ws, ws.logo)
    ws.parent_folder = create_folder(ws, "Programs")
    child = create_folder(ws, "Nightly", ws.parent_folder)
    ws.work_item = upload_video(ws, "Item edition", child)
    ws.work_folder = upload_video(ws, "Folder edition", child)
    ws.work_outside = upload_video(ws, "Outside edition")
    client = ws.client

    def embed_effects(preset, duplicate):
        item = client.get(f"/api/library/work/{ws.work_item}/appearance/embed", headers=ws.auth).get_json()
        assert item["is_default"] is False
        assert_embed(item, "#102030", ws.logo_digest)
        assert_embed(
            client.get(f"/api/library/work/{ws.work_folder}/appearance/embed", headers=ws.auth).get_json(),
            "#102030", ws.logo_digest,
        )
        assert_embed(
            client.get(f"/api/library/work/{ws.work_outside}/appearance/embed", headers=ws.auth).get_json(),
            "#102030", ws.logo_digest,
        )

    def embed_fallback(preset, duplicate):
        assert_embed_default(
            client.get(f"/api/library/work/{ws.work_folder}/appearance/embed", headers=ws.auth).get_json()
        )
        assert client.delete(
            f"/api/library/work/{ws.work_item}/appearance/embed", headers=ws.mut
        ).status_code == 200

    lifecycle(
        ws,
        "embed",
        {"theme": "dark", "background": "#101820", "text": "#f5f5ee", "show_title": False, "logo": ws.logo_digest},
        {"theme": "dark", "background": "#102030", "text": "#f5f5ee", "show_title": True, "logo": ws.logo_digest},
        edit_name="Embed Slate",
        check_effects=embed_effects,
        check_fallback=embed_fallback,
    )

    def watch_effects(preset, duplicate):
        item = client.get(f"/api/library/work/{ws.work_item}/appearance/watch", headers=ws.auth).get_json()
        assert item["is_default"] is False
        assert item["settings"]["background"] == "#102030"
        assert item["settings"]["theme"] == "dark"
        assert item["settings"]["show_title"] is False
        assert item["settings"]["logo"] == ws.logo_digest
        folder = client.get(f"/api/library/work/{ws.work_folder}/appearance/watch", headers=ws.auth).get_json()
        assert folder["is_default"] is True and folder["settings"]["background"] == "#102030"
        outside = client.get(f"/api/library/work/{ws.work_outside}/appearance/watch", headers=ws.auth).get_json()
        assert outside["settings"]["background"] == "#102030"
        page = client.get(f"/watch/work/{ws.work_item}")
        assert page.status_code == 200
        html = page.get_data(as_text=True)
        assert 'data-theme="dark"' in html and "--viewer-background:#102030" in html

    def watch_fallback(preset, duplicate):
        folder = client.get(f"/api/library/work/{ws.work_folder}/appearance/watch", headers=ws.auth).get_json()
        assert folder["settings"]["background"] == "#f5f5ee" and folder["settings"]["theme"] == "light"
        outside = client.get(f"/api/library/work/{ws.work_outside}/appearance/watch", headers=ws.auth).get_json()
        assert outside["settings"]["background"] == "#f5f5ee"
        assert client.delete(
            f"/api/library/work/{ws.work_item}/appearance/watch", headers=ws.mut
        ).status_code == 200

    lifecycle(
        ws,
        "watch",
        {"theme": "dark", "background": "#101820", "text": "#f5f5ee", "show_title": True, "logo": ws.logo_digest},
        {"theme": "dark", "background": "#102030", "text": "#f5f5ee", "show_title": False, "logo": ws.logo_digest},
        edit_name="Watch Night",
        check_effects=watch_effects,
        check_fallback=watch_fallback,
    )

    def theme_effects(preset, duplicate):
        item = client.get(f"/api/library/work/{ws.work_item}/appearance/watch", headers=ws.auth).get_json()
        assert item["settings"]["theme"] == "dark" and item["settings"]["background"] == "#331155"
        assert item["settings"]["font"] == "sans" and item["settings"]["show_chrome"] is True
        assert item["settings"]["ambient"] is False and item["settings"]["description"] is True
        assert item["settings"]["logo"] == ws.logo_digest
        folder = client.get(f"/api/library/work/{ws.work_folder}/appearance/watch", headers=ws.auth).get_json()
        assert folder["settings"]["background"] == "#331155" and folder["settings"]["font"] == "sans"
        outside = client.get(f"/api/library/work/{ws.work_outside}/appearance/watch", headers=ws.auth).get_json()
        assert outside["settings"]["background"] == "#331155"
        assert outside["settings"]["show_chrome"] is True and outside["settings"]["theme"] == "dark"
        html = client.get(f"/watch/work/{ws.work_item}").get_data(as_text=True)
        assert 'data-theme="dark"' in html and 'data-font="sans"' in html

    def theme_fallback(preset, duplicate):
        folder = client.get(f"/api/library/work/{ws.work_folder}/appearance/watch", headers=ws.auth).get_json()
        assert folder["settings"]["theme"] == "light" and folder["settings"]["background"] == "#f5f5ee"
        outside = client.get(f"/api/library/work/{ws.work_outside}/appearance/watch", headers=ws.auth).get_json()
        assert outside["settings"]["theme"] == "light"
        assert client.delete(
            f"/api/library/work/{ws.work_item}/appearance/watch", headers=ws.mut
        ).status_code == 200

    lifecycle(
        ws,
        "theme",
        {"theme": "dark", "background": "#221143", "text": "#f5f5ee", "font": "mono",
         "show_chrome": False, "ambient": True, "logo": ws.logo_digest},
        {"theme": "dark", "background": "#331155", "text": "#f5f5ee", "font": "sans",
         "show_chrome": True, "ambient": False, "logo": ws.logo_digest},
        edit_name="Midnight Page",
        check_effects=theme_effects,
        check_fallback=theme_fallback,
    )

    def registration_effects(preset, duplicate):
        item = client.get(f"/api/library/work/{ws.work_item}/registration", headers=ws.auth).get_json()
        assert item["revision"] is not None
        assert item["settings"]["enabled"] is True and item["settings"]["heading"] == "Register for nightly news"
        assert item["settings"]["appearance"]["background"] == "#654321"
        assert item["settings"]["appearance"]["logo"] == ws.logo_digest
        assert item["settings"]["appearance"]["background_image"] == ws.logo_digest
        for uid in (ws.work_folder, ws.work_outside):
            payload = client.get(f"/api/library/work/{uid}/registration", headers=ws.auth).get_json()
            assert payload["revision"] is not None
            assert payload["settings"]["enabled"] is True
            assert payload["settings"]["heading"] == "Register for nightly news"

    def registration_fallback(preset, duplicate):
        for uid in (ws.work_folder, ws.work_outside):
            payload = client.get(f"/api/library/work/{uid}/registration", headers=ws.auth).get_json()
            assert payload["revision"] is None
            assert payload["settings"]["enabled"] is False
            assert payload["settings"]["heading"] == "Register to watch"

    lifecycle(
        ws,
        "registration",
        {"enabled": True, "heading": "Register for the station", "description": "Join our audience",
         "privacy_url": "https://station.example.test/privacy", "first_name": "optional",
         "last_name": "optional",
         "appearance": {"logo": ws.logo_digest, "background_image": ws.logo_digest,
                        "background": "#123456", "overlay": "#ffffff", "opacity": 40,
                        "alignment": "center"}},
        {"enabled": True, "heading": "Register for nightly news",
         "description": "Join the nightly audience",
         "privacy_url": "https://station.example.test/news-privacy", "first_name": "required",
         "last_name": "off",
         "appearance": {"logo": ws.logo_digest, "background_image": ws.logo_digest,
                        "background": "#654321", "overlay": "#eeeeee", "opacity": 60,
                        "alignment": "start"}},
        edit_name="Arrival Form",
        check_effects=registration_effects,
        check_fallback=registration_fallback,
    )

    def create_review_link(uid, name):
        response = client.post(
            f"/api/library/work/{uid}/review-links", headers=ws.mut, json={"name": name}
        )
        assert response.status_code == 201, response.get_data(as_text=True)
        return response.get_json()

    create_review_link(ws.work_item, "Existing item review")
    create_review_link(ws.work_folder, "Existing folder review")
    review_secret = "Station review secret 2026"

    def review_effects(preset, duplicate):
        defaults = client.get("/api/review-defaults", headers=ws.auth).get_json()
        assert defaults["auto_create"] is True and defaults["allow_download"] is True
        assert defaults["allow_versions"] is False and defaults["dark"] is True
        assert defaults["show_other_videos"] is True and defaults["allow_comment"] is True
        assert defaults["logo"] == ws.logo_digest and defaults["password"] is True
        for uid in (ws.work_item, ws.work_folder):
            links = client.get(f"/api/library/work/{uid}/review-links", headers=ws.auth).get_json()
            assert links[0]["allow_download"] == 1 and links[0]["allow_versions"] == 0
            assert links[0]["dark"] is True and links[0]["show_other_videos"] is True
            assert links[0]["allow_comment"] is True and links[0]["password"] is True
            assert links[0]["logo"] == ws.logo_digest
        inherited = create_review_link(ws.work_folder, "Inherited folder review")
        for key, expected in (("allow_download", 1), ("allow_versions", 0), ("dark", True),
                              ("show_other_videos", True), ("allow_comment", True),
                              ("password", True), ("logo", ws.logo_digest)):
            assert inherited[key] == expected
        outside = create_review_link(ws.work_outside, "Inherited default review")
        assert outside["allow_download"] == 1 and outside["allow_versions"] == 0
        assert outside["dark"] is True and outside["password"] is True
        auto = upload_video(ws, "Auto review edition")
        links = client.get(f"/api/library/work/{auto}/review-links", headers=ws.auth).get_json()
        assert len(links) == 1 and links[0]["dark"] is True and links[0]["password"] is True

    def review_fallback(preset, duplicate):
        defaults = client.get("/api/review-defaults", headers=ws.auth).get_json()
        assert defaults["auto_create"] is False and defaults["allow_download"] is False
        assert defaults["allow_versions"] is False and defaults["dark"] is False
        assert defaults["password"] is False
        fresh = create_review_link(ws.work_folder, "Built-in review")
        assert fresh["allow_download"] == 0 and fresh["allow_versions"] == 0
        assert fresh["dark"] is False and fresh["password"] is False

    lifecycle(
        ws,
        "review",
        {"auto_create": True, "allow_versions": True, "allow_download": False, "dark": True,
         "show_other_videos": True, "allow_comment": False, "lifetime_seconds": 7200,
         "logo": ws.logo_digest},
        {"auto_create": True, "allow_versions": False, "allow_download": True, "dark": True,
         "show_other_videos": True, "allow_comment": True, "lifetime_seconds": 14400,
         "logo": ws.logo_digest},
        edit_name="Review Ready",
        password=review_secret,
        create_extra={"requires_new_password": True},
        check_effects=review_effects,
        check_fallback=review_fallback,
    )

    upload_secret = "Station upload secret 2026"

    def upload_effects(preset, duplicate):
        defaults = client.get("/api/library/upload-defaults", headers=ws.auth).get_json()
        assert defaults["visibility"] == "password" and defaults["has_password"] is True
        assert defaults["download"] is True
        assert defaults["upload_metadata"]["rating"] == "all"
        assert defaults["upload_metadata"]["license"] == "cc0"
        assert defaults["upload_metadata"]["allow_public_comments"] is True
        item_privacy = client.get(f"/api/library/work/{ws.work_item}/privacy", headers=ws.auth).get_json()
        assert item_privacy["visibility"] == "password" and item_privacy["has_password"] is True
        for uid in (ws.work_item, ws.work_folder):
            details = client.get(f"/api/library/work/{uid}/details", headers=ws.auth).get_json()
            assert (details["rating"], details["license"], details["allow_public_comments"]) == (
                "all", "cc0", True
            )
        folder_privacy = client.get(
            f"/api/library/folders/{ws.parent_folder}/privacy", headers=ws.auth
        ).get_json()
        assert folder_privacy["enabled"] is True and folder_privacy["has_password"] is True
        assert folder_privacy["settings"]["visibility"] == "password"
        assert folder_privacy["upload_metadata"]["rating"] == "all"
        assert folder_privacy["upload_metadata"]["license"] == "cc0"
        default_upload = upload_video(ws, "Default upload edition", privacy=None)
        assert client.get(
            f"/api/library/work/{default_upload}/privacy", headers=ws.auth
        ).get_json()["visibility"] == "password"
        inherited = upload_video(ws, "Folder upload edition", ws.parent_folder, privacy=None)
        assert client.get(
            f"/api/library/work/{inherited}/privacy", headers=ws.auth
        ).get_json()["visibility"] == "password"
        details = client.get(f"/api/library/work/{inherited}/details", headers=ws.auth).get_json()
        assert (details["rating"], details["license"], details["allow_public_comments"]) == (
            "all", "cc0", True
        )

    def upload_fallback(preset, duplicate):
        defaults = client.get("/api/library/upload-defaults", headers=ws.auth).get_json()
        assert defaults["visibility"] == "private" and defaults["has_password"] is False
        assert defaults["download"] is False and defaults["upload_metadata"] == {}
        fresh = upload_video(ws, "Built-in upload edition", privacy=None)
        assert client.get(
            f"/api/library/work/{fresh}/privacy", headers=ws.auth
        ).get_json()["visibility"] == "private"

    lifecycle(
        ws,
        "upload",
        {"visibility": "password", "embed": "disabled", "domains": [], "download": False,
         "upload_metadata": {"rating": "mature", "license": "by-sa", "allow_public_comments": False}},
        {"visibility": "password", "embed": "disabled", "domains": [], "download": True,
         "upload_metadata": {"rating": "all", "license": "cc0", "allow_public_comments": True}},
        edit_name="Protected Upload",
        password=upload_secret,
        create_extra={"requires_new_password": True},
        check_effects=upload_effects,
        check_fallback=upload_fallback,
    )


def test_unified_presets_scope_precedence(workspace):
    ws = workspace
    ws.logo = png_bytes()
    ws.logo_digest = upload_logo(ws, ws.logo)
    parent = create_folder(ws, "Programs")
    child = create_folder(ws, "Nightly", parent)
    item = upload_video(ws, "Item edition", child)
    folder_work = upload_video(ws, "Folder edition", child)
    outside = upload_video(ws, "Outside edition")
    client = ws.client

    def create(kind, name, settings, **extra):
        response = client.post(
            "/api/presets", headers=ws.mut,
            json={"kind": kind, "name": name, "settings": settings, **extra},
        )
        assert response.status_code == 201, response.get_data(as_text=True)
        return response.get_json()

    def set_default(uid, revision):
        response = client.post(
            "/api/presets/" + uid + "/default", headers=ws.mut, json={"revision": revision}
        )
        assert response.status_code == 200, response.get_data(as_text=True)
        return response.get_json()

    def apply(uid, revision, scope, target):
        response = client.post(
            "/api/presets/" + uid + "/apply", headers=ws.mut,
            json={"revision": revision, "scope": scope, "target": target},
        )
        assert response.status_code == 200, response.get_data(as_text=True)

    watch_default = create("watch", "Watch default",
                           {"theme": "light", "background": "#111111", "show_title": False})
    watch_folder = create("watch", "Watch folder",
                          {"theme": "light", "background": "#222222", "show_title": True})
    watch_item = create("watch", "Watch item",
                        {"theme": "light", "background": "#333333", "show_title": True})
    theme_default = create("theme", "Theme default", {"theme": "dark", "background": "#555555"})
    theme_folder = create("theme", "Theme folder", {"theme": "dark", "background": "#666666"})
    set_default(watch_default["id"], watch_default["revision"])
    set_default(theme_default["id"], theme_default["revision"])
    apply(watch_folder["id"], watch_folder["revision"], "folder", parent)
    apply(watch_item["id"], watch_item["revision"], "work", item)

    def appearance(uid):
        return client.get(
            f"/api/library/work/{uid}/appearance/watch", headers=ws.auth
        ).get_json()["settings"]

    assert appearance(outside)["background"] == "#555555"
    assert appearance(outside)["theme"] == "dark" and appearance(outside)["show_title"] is False
    assert appearance(folder_work)["background"] == "#555555"
    assert appearance(folder_work)["show_title"] is True and appearance(folder_work)["theme"] == "dark"
    assert appearance(item)["background"] == "#555555"
    assert appearance(item)["show_title"] is True and appearance(item)["theme"] == "dark"
    apply(theme_folder["id"], theme_folder["revision"], "folder", parent)
    assert appearance(folder_work)["background"] == "#666666"
    assert appearance(folder_work)["theme"] == "dark" and appearance(folder_work)["show_title"] is True
    assert appearance(item)["background"] == "#555555"

    reg_default = create("registration", "Registration default",
                         {"enabled": True, "heading": "Default form"})
    reg_folder = create("registration", "Registration folder",
                        {"enabled": True, "heading": "Folder form"})
    reg_item = create("registration", "Registration item",
                      {"enabled": True, "heading": "Item form"})
    set_default(reg_default["id"], reg_default["revision"])
    apply(reg_folder["id"], reg_folder["revision"], "folder", parent)
    apply(reg_item["id"], reg_item["revision"], "work", item)

    def heading(uid):
        return client.get(
            f"/api/library/work/{uid}/registration", headers=ws.auth
        ).get_json()["settings"]["heading"]

    assert heading(outside) == "Default form"
    assert heading(folder_work) == "Folder form"
    assert heading(item) == "Item form"

    review_default = create("review", "Review default",
                            {"auto_create": False, "allow_download": False, "dark": False,
                             "allow_versions": True})
    review_folder = create("review", "Review folder",
                           {"auto_create": False, "allow_download": True, "dark": True,
                            "allow_versions": False})
    review_item = create("review", "Review item",
                         {"auto_create": False, "allow_download": False, "dark": True,
                          "allow_versions": True})
    set_default(review_default["id"], review_default["revision"])
    folder_link = client.post(
        f"/api/library/folders/{parent}/review-links", headers=ws.mut,
        json={"name": "Folder scope review"},
    )
    assert folder_link.status_code == 201, folder_link.get_data(as_text=True)
    assert folder_link.get_json()["dark"] is False
    apply(review_folder["id"], review_folder["revision"], "folder", parent)
    apply(review_item["id"], review_item["revision"], "work", item)

    def review_link(target, scope):
        if scope == "folder":
            response = client.post(
                f"/api/library/folders/{target}/review-links", headers=ws.mut,
                json={"name": "Scoped folder review"},
            )
        else:
            response = client.post(
                f"/api/library/work/{target}/review-links", headers=ws.mut,
                json={"name": "Scoped item review"},
            )
        assert response.status_code == 201, response.get_data(as_text=True)
        return response.get_json()

    folder_links = client.get(
        f"/api/library/folders/{parent}/review-links", headers=ws.auth
    ).get_json()
    assert folder_links[0]["allow_download"] == 1 and folder_links[0]["dark"] is True
    assert folder_links[0]["allow_versions"] == 0
    assert review_link(child, "folder")["allow_download"] == 1
    assert review_link(item, "work")["allow_download"] == 0
    assert review_link(item, "work")["allow_versions"] == 1
    assert review_link(folder_work, "work")["dark"] is True
    assert review_link(outside, "work")["allow_versions"] == 1


def test_unified_presets_auth_csrf_and_team_roles(workspace):
    ws = workspace
    client = ws.client
    body = {"kind": "watch", "name": "Secure watch", "settings": {"theme": "dark"}}
    assert client.get("/api/presets").status_code == 403
    assert client.get("/api/presets", headers=ws.auth).status_code == 200
    assert client.post("/api/presets", headers=ws.auth, json=body).status_code == 403
    assert client.post(
        "/api/presets", headers=ws.mut | {"Origin": "https://elsewhere.test"}, json=body
    ).status_code == 403
    assert client.get(
        "/api/presets", headers=ws.auth | {"Origin": "https://elsewhere.test"}
    ).status_code == 403
    created = client.post("/api/presets", headers=ws.mut, json=body)
    assert created.status_code == 201
    uid = created.get_json()["id"]
    assert client.delete("/api/presets/" + uid, headers=ws.auth, json={}).status_code == 403

    invitation = client.post(
        "/api/team/invitations", headers=ws.mut,
        json={"email": "admin@example.test", "role": "admin"},
    )
    assert invitation.status_code == 201
    admin = ws.app.test_client()
    joined = admin.post(
        "/api/team/join",
        headers=LOGIN_HEADERS,
        json={
            "invitation": invitation.get_json()["path"].split("#", 1)[1],
            "name": "An administrator",
            "password": "Testing unified presets as admin",
        },
    )
    assert joined.status_code == 201
    admin_headers = LOGIN_HEADERS | {"Authorization": "Bearer team-session"}
    assert admin.get("/api/presets", headers=admin_headers).status_code == 403
    assert admin.post("/api/presets", headers=admin_headers, json=body).status_code == 403
    assert admin.delete("/api/presets/" + uid, headers=admin_headers, json={}).status_code == 403


def test_unified_presets_legacy_compatibility(workspace):
    ws = workspace
    client = ws.client
    work = upload_video(ws, "Legacy edition")

    watch = client.put(
        f"/api/library/work/{work}/appearance/watch",
        headers=ws.mut,
        json={"theme": "dark", "background": "#123456", "preset_name": "Legacy Watch"},
    )
    assert watch.status_code == 200, watch.get_data(as_text=True)
    listed = client.get("/api/presets?kind=watch", headers=ws.auth).get_json()["presets"]
    legacy_preset = next(preset for preset in listed if preset["name"] == "Legacy Watch")
    assert legacy_preset["settings"]["background"] == "#123456"
    edited = client.put(
        "/api/presets/" + legacy_preset["id"],
        headers=ws.mut,
        json={"revision": legacy_preset["revision"],
              "settings": {"theme": "light", "background": "#abcdef"}},
    )
    assert edited.status_code == 200
    legacy_view = client.get(f"/api/library/work/{work}/appearance/watch", headers=ws.auth).get_json()
    legacy_watch = next(
        preset for preset in legacy_view["presets"] if preset["name"] == "Legacy Watch"
    )
    assert legacy_watch["settings"]["background"] == "#abcdef"
    assert client.delete(
        "/api/library/appearance-preset/watch/Legacy%20Watch", headers=ws.mut
    ).status_code == 204
    listed = client.get("/api/presets?kind=watch", headers=ws.auth).get_json()["presets"]
    assert all(preset["name"] != "Legacy Watch" for preset in listed)

    current = client.get(f"/api/library/work/{work}/registration", headers=ws.auth).get_json()
    registration = client.put(
        f"/api/library/work/{work}/registration",
        headers=ws.mut,
        json={
            "revision": current["revision"],
            "settings": current["settings"] | {"enabled": True, "heading": "Legacy registration"},
            "preset_name": "Legacy Registration",
        },
    )
    assert registration.status_code == 200, registration.get_data(as_text=True)
    listed = client.get("/api/presets?kind=registration", headers=ws.auth).get_json()["presets"]
    legacy_reg = next(preset for preset in listed if preset["name"] == "Legacy Registration")
    assert legacy_reg["settings"]["enabled"] is True
    assert legacy_reg["settings"]["heading"] == "Legacy registration"
    renamed = client.put(
        "/api/presets/" + legacy_reg["id"],
        headers=ws.mut,
        json={"revision": legacy_reg["revision"], "name": "Unified Registration"},
    )
    assert renamed.status_code == 200
    legacy_view = client.get(f"/api/library/work/{work}/registration", headers=ws.auth).get_json()
    assert "Unified Registration" in legacy_view["presets"]
    assert "Legacy Registration" not in legacy_view["presets"]

    review = client.put(
        "/api/review-defaults", headers=ws.mut,
        json={"auto_create": True, "allow_versions": True, "dark": True},
    )
    assert review.status_code == 200
    listed = client.get("/api/presets?kind=review", headers=ws.auth).get_json()
    review_default = next(preset for preset in listed["presets"] if preset["workspace_default"])
    assert review_default["name"] == "Workspace review defaults"
    assert review_default["settings"]["auto_create"] is True and review_default["settings"]["dark"] is True
    chosen = client.post(
        "/api/presets", headers=ws.mut,
        json={"kind": "review", "name": "Review Choice",
              "settings": {"auto_create": False, "allow_versions": True, "dark": False}},
    )
    assert chosen.status_code == 201
    chosen = chosen.get_json()
    defaulted = client.post(
        "/api/presets/" + chosen["id"] + "/default", headers=ws.mut,
        json={"revision": chosen["revision"]},
    )
    assert defaulted.status_code == 200
    legacy_review = client.get("/api/review-defaults", headers=ws.auth).get_json()
    assert legacy_review["auto_create"] is False and legacy_review["dark"] is False
    assert legacy_review["allow_versions"] is True
    assert client.put(
        "/api/review-defaults", headers=ws.mut,
        json={"auto_create": True, "allow_versions": False, "dark": False},
    ).status_code == 200
    synced_work = upload_video(ws, "Legacy review sync edition")
    synced_links = client.get(
        f"/api/library/work/{synced_work}/review-links", headers=ws.auth
    ).get_json()
    assert len(synced_links) == 1
    assert synced_links[0]["allow_versions"] == 0 and synced_links[0]["dark"] is False

    upload = client.put(
        "/api/library/upload-defaults", headers=ws.mut,
        json={"visibility": "unlisted", "embed": "anywhere", "domains": [], "download": False,
              "upload_metadata": {"license": "cc0"}},
    )
    assert upload.status_code == 200
    listed = client.get("/api/presets?kind=upload", headers=ws.auth).get_json()
    upload_default = next(preset for preset in listed["presets"] if preset["workspace_default"])
    assert upload_default["name"] == "Workspace upload defaults"
    assert upload_default["settings"]["visibility"] == "unlisted"
    assert upload_default["settings"]["upload_metadata"]["license"] == "cc0"
    chosen = client.post(
        "/api/presets", headers=ws.mut,
        json={"kind": "upload", "name": "Upload Choice",
              "settings": {"visibility": "embed_only", "embed": "anywhere", "domains": [],
                           "download": True, "upload_metadata": {"license": "by"}}},
    )
    assert chosen.status_code == 201
    chosen = chosen.get_json()
    defaulted = client.post(
        "/api/presets/" + chosen["id"] + "/default", headers=ws.mut,
        json={"revision": chosen["revision"]},
    )
    assert defaulted.status_code == 200
    legacy_upload = client.get("/api/library/upload-defaults", headers=ws.auth).get_json()
    assert legacy_upload["visibility"] == "embed_only" and legacy_upload["download"] is True
    assert legacy_upload["upload_metadata"]["license"] == "by"

    assert client.put(
        f"/api/library/work/{work}/appearance/watch", headers=ws.mut,
        json={"theme": "dark", "preset_name": "Legacy Listed"},
    ).status_code == 200
    entries = client.get("/api/team/presets", headers=ws.mut).get_json()["entries"]
    assert any(entry["kind"] == "video_appearance_preset" and entry["name"] == "Legacy Listed"
               for entry in entries)
    portable = client.get(
        "/api/team/presets/export", headers=ws.auth,
        query_string={"kind": "video_appearance_preset", "surface": "watch", "name": "Legacy Listed"},
    )
    assert portable.status_code == 200, portable.get_data(as_text=True)
    legacy_package = portable.get_json()
    legacy_package["record"]["name"] = "Legacy Imported Watch"
    imported_watch = client.post("/api/presets/import", headers=ws.mut, json=legacy_package)
    assert imported_watch.status_code == 200, imported_watch.get_data(as_text=True)
    assert imported_watch.get_json()["name"] == "Legacy Imported Watch"
    listed = client.get("/api/presets?kind=watch", headers=ws.auth).get_json()["presets"]
    assert any(preset["name"] == "Legacy Imported Watch" for preset in listed)
    imported = client.post(
        "/api/team/presets/import", headers=ws.mut,
        json={"kind": "viewer_form_preset", "record": {
            "name": "Legacy Imported Form",
            "settings": {"enabled": True, "heading": "Imported legacy form"},
        }},
    )
    assert imported.status_code == 200, imported.get_data(as_text=True)
    listed = client.get("/api/presets?kind=registration", headers=ws.auth).get_json()["presets"]
    assert any(preset["name"] == "Legacy Imported Form" for preset in listed)


def test_unified_presets_asset_and_password_safety(workspace):
    ws = workspace
    client = ws.client
    logo = png_bytes()
    digest = upload_logo(ws, logo)

    watch = client.post(
        "/api/presets", headers=ws.mut,
        json={"kind": "watch", "name": "Artwork watch",
              "settings": {"theme": "dark", "background": "#102030", "logo": digest}},
    )
    assert watch.status_code == 201
    watch = watch.get_json()
    exported = client.get("/api/presets/" + watch["id"] + "/export", headers=ws.auth)
    assert exported.status_code == 200
    package = exported.get_json()
    asset = package["assets"]["logo"]
    assert asset["sha256"] == digest and base64.b64decode(asset["data"]) == logo
    tampered = json.loads(json.dumps(package))
    tampered["assets"]["logo"]["data"] = base64.b64encode(b"not the logo").decode()
    tampered["record"]["name"] = "Artwork tampered"
    rejected = client.post("/api/presets/import", headers=ws.mut, json=tampered)
    assert rejected.status_code == 400 and "checksum" in rejected.get_data(as_text=True)
    with closing(sqlite3.connect(ws.db)) as db, db:
        db.execute("UPDATE review_logo SET content=? WHERE digest=?", (b"corrupted", digest))
    broken = client.get("/api/presets/" + watch["id"] + "/export", headers=ws.auth)
    assert broken.status_code == 409
    with closing(sqlite3.connect(ws.db)) as db, db:
        db.execute("UPDATE review_logo SET content=? WHERE digest=?", (logo, digest))

    review_secret = "Initial review password"
    replacement_secret = "Replacement review password"
    review = client.post(
        "/api/presets", headers=ws.mut,
        json={"kind": "review", "name": "Protected review", "requires_new_password": True,
              "settings": {"auto_create": True, "dark": True, "logo": digest}},
    )
    assert review.status_code == 201
    review = review.get_json()
    defaulted = client.post(
        "/api/presets/" + review["id"] + "/default", headers=ws.mut,
        json={"revision": review["revision"], "password": review_secret},
    )
    assert defaulted.status_code == 200
    package = client.get("/api/presets/" + review["id"] + "/export", headers=ws.auth).get_json()
    serialized = json.dumps(package)
    assert_no_secrets(serialized, review_secret)
    assert package["record"]["requires_new_password"] is True
    conflict = client.post(
        "/api/presets/import", headers=ws.mut,
        json=package | {"replace": False, "password": review_secret},
    )
    assert conflict.status_code == 409
    missing = client.post(
        "/api/presets/import", headers=ws.mut,
        json=package | {"replace": True},
    )
    assert missing.status_code == 400
    replaced = client.post(
        "/api/presets/import", headers=ws.mut,
        json=package | {"replace": True, "password": replacement_secret},
    )
    assert replaced.status_code == 200, replaced.get_data(as_text=True)
    with closing(sqlite3.connect(ws.db)) as db:
        [hash_value] = db.execute("SELECT password_hash FROM review_defaults").fetchone()
    assert check_password_hash(hash_value, replacement_secret)
    assert not check_password_hash(hash_value, review_secret)

    upload_secret = "Initial upload password"
    upload_replacement = "Replacement upload password"
    upload = client.post(
        "/api/presets", headers=ws.mut,
        json={"kind": "upload", "name": "Protected upload", "requires_new_password": True,
              "settings": {"visibility": "password", "embed": "disabled", "domains": [],
                           "download": False}},
    )
    assert upload.status_code == 201
    upload = upload.get_json()
    defaulted = client.post(
        "/api/presets/" + upload["id"] + "/default", headers=ws.mut,
        json={"revision": upload["revision"], "password": upload_secret},
    )
    assert defaulted.status_code == 200
    package = client.get("/api/presets/" + upload["id"] + "/export", headers=ws.auth).get_json()
    assert_no_secrets(json.dumps(package), upload_secret)
    assert package["record"]["requires_new_password"] is True
    missing = client.post(
        "/api/presets/import", headers=ws.mut,
        json=package | {"replace": True},
    )
    assert missing.status_code == 400
    replaced = client.post(
        "/api/presets/import", headers=ws.mut,
        json=package | {"replace": True, "password": upload_replacement},
    )
    assert replaced.status_code == 200, replaced.get_data(as_text=True)
    with closing(sqlite3.connect(ws.db)) as db:
        [hash_value] = db.execute("SELECT password_hash FROM library_upload_defaults").fetchone()
    assert check_password_hash(hash_value, upload_replacement)
    assert not check_password_hash(hash_value, upload_secret)

    other_upload = client.post(
        "/api/presets", headers=ws.mut,
        json={"kind": "upload", "name": "Second protected upload",
              "requires_new_password": True,
              "settings": {"visibility": "password", "embed": "disabled", "domains": [],
                           "download": False}},
    )
    assert other_upload.status_code == 201
    other_upload = other_upload.get_json()
    denied_switch = client.post(
        "/api/presets/" + other_upload["id"] + "/default", headers=ws.mut,
        json={"revision": other_upload["revision"]},
    )
    assert denied_switch.status_code == 400
    switched_password = "Switched upload password"
    switched = client.post(
        "/api/presets/" + other_upload["id"] + "/default", headers=ws.mut,
        json={"revision": other_upload["revision"], "password": switched_password},
    )
    assert switched.status_code == 200, switched.get_data(as_text=True)
    with closing(sqlite3.connect(ws.db)) as db:
        [hash_value] = db.execute("SELECT password_hash FROM library_upload_defaults").fetchone()
    assert check_password_hash(hash_value, switched_password)

    target = ws.tmp / "institution-export"
    export(ws.root, ws.db, target)
    raw = (target / "rights-and-routes.json").read_text(encoding="utf-8")
    rights = json.loads(raw)
    assert {row["kind"] for row in rights["workspace_preset"]} >= {"watch", "review", "upload"}
    assert_no_secrets(raw, review_secret, replacement_secret, upload_secret, upload_replacement)
    assert rights["preset_artwork"][digest]["mime"] == "image/png"


def test_workspace_presets_navigation_shell(workspace):
    ws = workspace
    client = ws.client

    operator_page = client.get("/team/presets", headers=ws.auth)
    assert operator_page.status_code == 200
    operator_html = operator_page.get_data(as_text=True)
    assert 'aria-label="Operator workspace"' in operator_html
    assert 'href="/watch">Watch</a>' in operator_html
    assert 'aria-label="Team workspace navigation"' not in operator_html

    team_page = client.get("/team/presets?team=1", headers=ws.auth)
    assert team_page.status_code == 200
    team_html = team_page.get_data(as_text=True)
    assert 'aria-label="Team workspace navigation"' in team_html
    assert 'href="/team/presets?team=1"' in team_html
    assert 'aria-label="Operator workspace"' not in team_html

    invitation = client.post(
        "/api/team/invitations", headers=ws.mut,
        json={"email": "navigation-admin@example.test", "role": "admin"},
    )
    assert invitation.status_code == 201
    admin = ws.app.test_client()
    joined = admin.post(
        "/api/team/join", headers=LOGIN_HEADERS,
        json={
            "invitation": invitation.get_json()["path"].split("#", 1)[1],
            "name": "Navigation administrator",
            "password": "Testing preset navigation as admin",
        },
    )
    assert joined.status_code == 201
    admin_headers = LOGIN_HEADERS | {"Authorization": "Bearer team-session"}
    admin_operator = admin.get("/team/presets", headers=admin_headers)
    assert admin_operator.status_code == 200
    assert 'aria-label="Operator workspace"' in admin_operator.get_data(as_text=True)
    admin_team = admin.get("/team/presets?team=1", headers=admin_headers)
    assert admin_team.status_code == 200
    admin_team_html = admin_team.get_data(as_text=True)
    assert 'aria-label="Team workspace navigation"' in admin_team_html
    assert 'href="/team/presets?team=1"' in admin_team_html


def test_unified_presets_empty_password_cannot_downgrade(workspace):
    ws = workspace
    client = ws.client
    work = upload_video(ws, "Empty password work")

    review = client.post(
        "/api/presets", headers=ws.mut,
        json={"kind": "review", "name": "Guarded review", "requires_new_password": True,
              "settings": {"auto_create": False, "dark": True}},
    )
    assert review.status_code == 201
    review = review.get_json()
    review_secret = "Guarded review secret"
    defaulted = client.post(
        "/api/presets/" + review["id"] + "/default", headers=ws.mut,
        json={"revision": review["revision"], "password": review_secret},
    )
    assert defaulted.status_code == 200
    review_revision = defaulted.get_json()["revision"]
    with closing(sqlite3.connect(ws.db)) as db:
        [review_hash] = db.execute("SELECT password_hash FROM review_defaults").fetchone()
    assert check_password_hash(review_hash, review_secret)

    for action, body in (
        ("default", {"revision": review_revision, "password": ""}),
        ("apply", {"revision": review_revision, "scope": "work", "target": work, "password": ""}),
    ):
        denied = client.post(
            "/api/presets/" + review["id"] + "/" + action, headers=ws.mut, json=body
        )
        assert denied.status_code == 400, denied.get_data(as_text=True)
    denied_update = client.put(
        "/api/presets/" + review["id"], headers=ws.mut,
        json={"revision": review_revision, "password": ""},
    )
    assert denied_update.status_code == 400, denied_update.get_data(as_text=True)
    with closing(sqlite3.connect(ws.db)) as db:
        [review_hash_after] = db.execute("SELECT password_hash FROM review_defaults").fetchone()
        review_requires = db.execute(
            "SELECT requires_password FROM workspace_preset WHERE id=?", (review["id"],)
        ).fetchone()[0]
        review_applies = db.execute(
            "SELECT count(*) FROM workspace_preset_apply WHERE preset_id=?", (review["id"],)
        ).fetchone()[0]
    assert review_hash_after == review_hash and review_requires == 1 and review_applies == 0

    upload = client.post(
        "/api/presets", headers=ws.mut,
        json={"kind": "upload", "name": "Guarded upload", "requires_new_password": True,
              "settings": {"visibility": "password", "embed": "disabled", "domains": [],
                           "download": False}},
    )
    assert upload.status_code == 201
    upload = upload.get_json()
    upload_secret = "Guarded upload secret"
    defaulted = client.post(
        "/api/presets/" + upload["id"] + "/default", headers=ws.mut,
        json={"revision": upload["revision"], "password": upload_secret},
    )
    assert defaulted.status_code == 200
    upload_revision = defaulted.get_json()["revision"]
    with closing(sqlite3.connect(ws.db)) as db:
        [upload_hash] = db.execute(
            "SELECT password_hash FROM library_upload_defaults WHERE actor='operator'"
        ).fetchone()
    assert check_password_hash(upload_hash, upload_secret)

    for action, body in (
        ("default", {"revision": upload_revision, "password": ""}),
        ("apply", {"revision": upload_revision, "scope": "work", "target": work, "password": ""}),
    ):
        denied = client.post(
            "/api/presets/" + upload["id"] + "/" + action, headers=ws.mut, json=body
        )
        assert denied.status_code == 400, denied.get_data(as_text=True)
    denied_update = client.put(
        "/api/presets/" + upload["id"], headers=ws.mut,
        json={"revision": upload_revision, "password": ""},
    )
    assert denied_update.status_code == 400, denied_update.get_data(as_text=True)
    with closing(sqlite3.connect(ws.db)) as db:
        [upload_hash_after] = db.execute(
            "SELECT password_hash FROM library_upload_defaults WHERE actor='operator'"
        ).fetchone()
        upload_requires = db.execute(
            "SELECT requires_password FROM workspace_preset WHERE id=?", (upload["id"],)
        ).fetchone()[0]
        upload_applies = db.execute(
            "SELECT count(*) FROM workspace_preset_apply WHERE preset_id=?", (upload["id"],)
        ).fetchone()[0]
    assert upload_hash_after == upload_hash and upload_requires == 1 and upload_applies == 0
    privacy = client.get(f"/api/library/work/{work}/privacy", headers=ws.auth).get_json()
    assert privacy["visibility"] == "public"


def test_unified_presets_metadata_theme_watch_collision(workspace):
    ws = workspace
    client = ws.client
    folder = create_folder(ws, "Metadata folder")
    second_folder = create_folder(ws, "Reverse metadata folder")

    def create(kind, name, settings):
        response = client.post(
            "/api/presets", headers=ws.mut,
            json={"kind": kind, "name": name, "settings": settings},
        )
        assert response.status_code == 201, response.get_data(as_text=True)
        return response.get_json()

    def metadata_snapshot():
        folder_metadata = client.get(
            f"/api/library/folders/{folder}/privacy", headers=ws.auth
        ).get_json()["upload_metadata"]
        defaults_metadata = client.get(
            "/api/library/upload-defaults", headers=ws.auth
        ).get_json()["upload_metadata"]
        upload_metadata = client.get(
            "/api/presets/" + upload["id"], headers=ws.auth
        ).get_json()["settings"]["upload_metadata"]
        return folder_metadata, defaults_metadata, upload_metadata

    create("theme", "Festival", {"theme": "dark", "background": "#331155"})
    response = client.put(
        f"/api/library/folders/{folder}/privacy", headers=ws.mut,
        json={"upload_metadata": {"theme_preset": "Festival"}},
    )
    assert response.status_code == 200, response.get_data(as_text=True)
    watch = create("watch", "Festival", {"theme": "light", "background": "#102030"})
    response = client.put(
        f"/api/library/folders/{folder}/privacy", headers=ws.mut,
        json={"upload_metadata": {"page_preset": "Festival", "theme_preset": "Festival"}},
    )
    assert response.status_code == 200, response.get_data(as_text=True)
    response = client.put(
        "/api/library/upload-defaults", headers=ws.mut,
        json={"visibility": "private", "embed": "disabled", "domains": [], "download": False,
              "upload_metadata": {"page_preset": "Festival", "theme_preset": "Festival"}},
    )
    assert response.status_code == 200, response.get_data(as_text=True)
    upload = create(
        "upload", "Upload references",
        {"visibility": "private", "embed": "disabled", "domains": [], "download": False,
         "upload_metadata": {"page_preset": "Festival", "theme_preset": "Festival"}},
    )
    expected_both = {"page_preset": "Festival", "theme_preset": "Festival"}
    assert metadata_snapshot() == (expected_both, expected_both, expected_both)

    renamed = client.put(
        "/api/presets/" + watch["id"], headers=ws.mut,
        json={"revision": watch["revision"], "name": "Watch Festival"},
    )
    assert renamed.status_code == 200, renamed.get_data(as_text=True)
    renamed = renamed.get_json()
    expected_watch = {"page_preset": "Watch Festival", "theme_preset": "Festival"}
    assert metadata_snapshot() == (expected_watch, expected_watch, expected_watch)
    deleted = client.delete(
        "/api/presets/" + watch["id"], headers=ws.mut,
        json={"revision": renamed["revision"]},
    )
    assert deleted.status_code == 204, deleted.get_data(as_text=True)
    expected_theme = {"theme_preset": "Festival"}
    assert metadata_snapshot() == (expected_theme, expected_theme, expected_theme)

    create("watch", "Evening", {"theme": "light", "background": "#223344"})
    evening_theme = create("theme", "Evening", {"theme": "dark", "background": "#445566"})
    response = client.put(
        f"/api/library/folders/{second_folder}/privacy", headers=ws.mut,
        json={"upload_metadata": {"theme_preset": "Evening"}},
    )
    assert response.status_code == 200, response.get_data(as_text=True)
    renamed_theme = client.put(
        "/api/presets/" + evening_theme["id"], headers=ws.mut,
        json={"revision": evening_theme["revision"], "name": "Evening Theme"},
    )
    assert renamed_theme.status_code == 200, renamed_theme.get_data(as_text=True)
    reverse_metadata = client.get(
        f"/api/library/folders/{second_folder}/privacy", headers=ws.auth
    ).get_json()["upload_metadata"]
    assert reverse_metadata == {"theme_preset": "Evening"}
    evening_theme = create("theme", "Evening", {"theme": "dark", "background": "#556677"})
    deleted_theme = client.delete(
        "/api/presets/" + evening_theme["id"], headers=ws.mut,
        json={"revision": evening_theme["revision"]},
    )
    assert deleted_theme.status_code == 204, deleted_theme.get_data(as_text=True)
    reverse_metadata = client.get(
        f"/api/library/folders/{second_folder}/privacy", headers=ws.auth
    ).get_json()["upload_metadata"]
    assert reverse_metadata == {"theme_preset": "Evening"}


def test_unified_presets_non_owner_legacy_upload_isolation(workspace):
    ws = workspace
    client = ws.client
    invitation = client.post(
        "/api/team/invitations", headers=ws.mut,
        json={"email": "legacy-upload-admin@example.test", "role": "admin"},
    )
    assert invitation.status_code == 201
    admin = ws.app.test_client()
    joined = admin.post(
        "/api/team/join", headers=LOGIN_HEADERS,
        json={
            "invitation": invitation.get_json()["path"].split("#", 1)[1],
            "name": "Legacy upload administrator",
            "password": "Testing legacy upload isolation",
        },
    )
    assert joined.status_code == 201
    admin_headers = LOGIN_HEADERS | {"Authorization": "Bearer team-session"}
    assert admin.get("/api/presets", headers=admin_headers).status_code == 403

    admin_public = {"visibility": "public", "embed": "anywhere", "domains": [], "download": True}
    changed = admin.put("/api/library/upload-defaults", headers=admin_headers, json=admin_public)
    assert changed.status_code == 200, changed.get_data(as_text=True)
    assert admin.get("/api/library/upload-defaults", headers=admin_headers).get_json()[
        "visibility"
    ] == "public"
    owner_presets = client.get("/api/presets?kind=upload", headers=ws.auth).get_json()
    assert owner_presets["presets"] == []
    owner_defaults = client.get("/api/library/upload-defaults", headers=ws.auth).get_json()
    assert owner_defaults["visibility"] == "private"

    owner_preset = client.post(
        "/api/presets", headers=ws.mut,
        json={"kind": "upload", "name": "Owner upload default", "default": True,
              "settings": {"visibility": "unlisted", "embed": "anywhere", "domains": [],
                           "download": False}},
    )
    assert owner_preset.status_code == 201, owner_preset.get_data(as_text=True)
    owner_preset = owner_preset.get_json()
    changed = admin.put("/api/library/upload-defaults", headers=admin_headers, json=admin_public)
    assert changed.status_code == 200, changed.get_data(as_text=True)
    assert admin.get("/api/library/upload-defaults", headers=admin_headers).get_json()[
        "visibility"
    ] == "public"
    owner_presets = client.get("/api/presets?kind=upload", headers=ws.auth).get_json()
    assert [preset["id"] for preset in owner_presets["presets"]] == [owner_preset["id"]]
    assert owner_presets["presets"][0]["settings"]["visibility"] == "unlisted"
    assert owner_presets["defaults"]["upload"] == owner_preset["id"]
    owner_defaults = client.get("/api/library/upload-defaults", headers=ws.auth).get_json()
    assert owner_defaults["visibility"] == "unlisted"

    imported = admin.post(
        "/api/team/presets/import", headers=admin_headers,
        json={"kind": "library_upload_defaults", "replace": True,
              "record": {"actor": "foreign:identity", "requires_new_password": False,
                         "settings": {"visibility": "private", "embed": "disabled"}}},
    )
    assert imported.status_code == 200, imported.get_data(as_text=True)
    owner_presets = client.get("/api/presets?kind=upload", headers=ws.auth).get_json()
    assert [preset["id"] for preset in owner_presets["presets"]] == [owner_preset["id"]]
    assert owner_presets["presets"][0]["settings"]["visibility"] == "unlisted"
    assert client.get("/api/library/upload-defaults", headers=ws.auth).get_json()[
        "visibility"
    ] == "unlisted"
    assert admin.get("/api/library/upload-defaults", headers=admin_headers).get_json()[
        "visibility"
    ] == "private"


def test_unified_presets_unicode_legacy_names_survive_sync(workspace):
    ws = workspace
    client = ws.client
    watch_settings = json.dumps({"theme": "dark", "background": "#224466"})
    form_settings = json.dumps({"enabled": True, "heading": "Unicode registration"})

    def sync():
        with closing(sqlite3.connect(ws.db)) as db, db:
            db.row_factory = sqlite3.Row
            unified_presets.sync_from_legacy(db, "operator")

    with closing(sqlite3.connect(ws.db)) as db, db:
        db.execute(
            "INSERT INTO video_appearance_preset(surface,name,settings) VALUES('watch',?,?)",
            ("CAFÉ", watch_settings),
        )
        db.execute(
            "INSERT INTO video_appearance_preset(surface,name,settings) VALUES('watch',?,?)",
            ("café", watch_settings),
        )
        db.execute(
            "INSERT INTO viewer_form_preset(name,settings) VALUES(?,?)",
            ("CAFÉ", form_settings),
        )
    sync()

    def fetch(kind):
        response = client.get("/api/presets?kind=" + kind, headers=ws.auth)
        assert response.status_code == 200, response.get_data(as_text=True)
        return response.get_json()["presets"]

    first_watch = fetch("watch")
    second_watch = fetch("watch")
    assert {preset["name"] for preset in first_watch} == {"CAFÉ", "café"}
    assert {preset["name"]: preset["revision"] for preset in first_watch} == {
        preset["name"]: preset["revision"] for preset in second_watch
    }
    first_registration = fetch("registration")
    second_registration = fetch("registration")
    assert [preset["name"] for preset in first_registration] == ["CAFÉ"]
    assert first_registration[0]["revision"] == second_registration[0]["revision"]
    with closing(sqlite3.connect(ws.db)) as db:
        assert db.execute(
            "SELECT count(*) FROM video_appearance_preset WHERE surface='watch' AND name IN (?,?)",
            ("CAFÉ", "café"),
        ).fetchone()[0] == 2
        id_before, revision_before = db.execute(
            """SELECT id,revision FROM workspace_preset
               WHERE kind='watch' AND name=?""", ("CAFÉ",)
        ).fetchone()

    with closing(sqlite3.connect(ws.db)) as db, db:
        db.execute(
            "INSERT INTO video_appearance_preset(surface,name,settings) VALUES('watch',?,?)",
            ("MÉLANGE", watch_settings),
        )
    sync()
    migrated = fetch("watch")
    migrated_row = next(preset for preset in migrated if preset["name"] == "MÉLANGE")
    with closing(sqlite3.connect(ws.db)) as db, db:
        db.execute(
            "UPDATE workspace_preset SET legacy_key=? WHERE id=?",
            ("appearance:watch:mélange", migrated_row["id"]),
        )
    sync()
    migrated_again = fetch("watch")
    assert any(preset["name"] == "MÉLANGE" for preset in migrated_again)
    with closing(sqlite3.connect(ws.db)) as db:
        legacy_key = db.execute(
            "SELECT legacy_key FROM workspace_preset WHERE id=?", (migrated_row["id"],)
        ).fetchone()[0]
        assert legacy_key == "appearance:watch:MÉLANGE"
        assert db.execute(
            "SELECT id FROM workspace_preset WHERE kind='watch' AND name=?", ("CAFÉ",)
        ).fetchone()[0] == id_before
        assert db.execute(
            "SELECT revision FROM workspace_preset WHERE id=?", (id_before,)
        ).fetchone()[0] == revision_before


def test_unified_presets_review_apply_password_lifecycle(workspace):
    ws = workspace
    client = ws.client
    folder = create_folder(ws, "Review hashes")
    work = upload_video(ws, "Review hash work")
    review = client.post(
        "/api/presets", headers=ws.mut,
        json={"kind": "review", "name": "Protected review", "requires_new_password": True,
              "settings": {"auto_create": False, "dark": True}},
    )
    assert review.status_code == 201
    review = review.get_json()
    default_secret = "Default review password 2026"
    folder_secret = "Folder review password 2026"
    defaulted = client.post(
        "/api/presets/" + review["id"] + "/default", headers=ws.mut,
        json={"revision": review["revision"], "password": default_secret},
    )
    assert defaulted.status_code == 200, defaulted.get_data(as_text=True)
    defaulted = defaulted.get_json()
    applied = client.post(
        "/api/presets/" + review["id"] + "/apply", headers=ws.mut,
        json={"revision": defaulted["revision"], "scope": "folder", "target": folder,
              "password": folder_secret},
    )
    assert applied.status_code == 200, applied.get_data(as_text=True)
    with closing(sqlite3.connect(ws.db)) as db:
        [apply_hash] = db.execute(
            """SELECT password_hash FROM workspace_preset_apply
               WHERE kind='review' AND scope='folder' AND target=?""", (folder,)
        ).fetchone()
    assert check_password_hash(apply_hash, folder_secret)
    assert not check_password_hash(apply_hash, default_secret)

    downgraded = client.put(
        "/api/presets/" + review["id"], headers=ws.mut,
        json={"revision": defaulted["revision"], "requires_new_password": False},
    )
    assert downgraded.status_code == 200, downgraded.get_data(as_text=True)
    downgraded = downgraded.get_json()
    assert downgraded["requires_new_password"] is False
    with closing(sqlite3.connect(ws.db)) as db:
        assert db.execute("SELECT password_hash FROM review_defaults").fetchone()[0] is None
        assert db.execute(
            "SELECT password_hash FROM workspace_preset_default WHERE kind='review'"
        ).fetchone()[0] is None
        assert db.execute(
            """SELECT password_hash FROM workspace_preset_apply
               WHERE kind='review' AND scope='folder' AND target=?""", (folder,)
        ).fetchone()[0] is None
    folder_link = client.post(
        f"/api/library/folders/{folder}/review-links", headers=ws.mut,
        json={"name": "Unlocked folder review"},
    )
    assert folder_link.status_code == 201, folder_link.get_data(as_text=True)
    folder_link = folder_link.get_json()
    assert folder_link["password"] is False
    with closing(sqlite3.connect(ws.db)) as db:
        assert db.execute(
            "SELECT password_hash FROM review_link WHERE id=?", (folder_link["id"],)
        ).fetchone()[0] is None

    new_secret = "New default review password 2026"
    reprotected = client.put(
        "/api/presets/" + review["id"], headers=ws.mut,
        json={"revision": downgraded["revision"], "password": new_secret},
    )
    assert reprotected.status_code == 200, reprotected.get_data(as_text=True)
    assert reprotected.get_json()["requires_new_password"] is True
    with closing(sqlite3.connect(ws.db)) as db:
        [new_hash] = db.execute("SELECT password_hash FROM review_defaults").fetchone()
        [apply_hash] = db.execute(
            """SELECT password_hash FROM workspace_preset_apply
               WHERE kind='review' AND scope='folder' AND target=?""", (folder,)
        ).fetchone()
    assert check_password_hash(new_hash, new_secret)
    assert check_password_hash(apply_hash, new_secret)

    open_review = client.post(
        "/api/presets", headers=ws.mut,
        json={"kind": "review", "name": "Open review",
              "settings": {"auto_create": False, "dark": False}},
    )
    assert open_review.status_code == 201
    open_review = open_review.get_json()
    applied = client.post(
        "/api/presets/" + open_review["id"] + "/apply", headers=ws.mut,
        json={"revision": open_review["revision"], "scope": "work", "target": work},
    )
    assert applied.status_code == 200, applied.get_data(as_text=True)
    with closing(sqlite3.connect(ws.db)) as db:
        assert db.execute(
            """SELECT password_hash FROM workspace_preset_apply
               WHERE kind='review' AND scope='work' AND target=?""", (work,)
        ).fetchone()[0] is None
    work_link = client.post(
        f"/api/library/work/{work}/review-links", headers=ws.mut,
        json={"name": "Open work review"},
    )
    assert work_link.status_code == 201, work_link.get_data(as_text=True)
    assert work_link.get_json()["password"] is False


def test_unified_presets_work_appearance_snapshot_composition(workspace):
    ws = workspace
    client = ws.client
    work = upload_video(ws, "Snapshot work")

    def create(kind, name, settings):
        response = client.post(
            "/api/presets", headers=ws.mut,
            json={"kind": kind, "name": name, "settings": settings},
        )
        assert response.status_code == 201, response.get_data(as_text=True)
        return response.get_json()

    def apply(preset, target):
        response = client.post(
            "/api/presets/" + preset["id"] + "/apply", headers=ws.mut,
            json={"revision": preset["revision"], "scope": "work", "target": target},
        )
        assert response.status_code == 200, response.get_data(as_text=True)

    watch_one = create("watch", "Watch one",
                       {"theme": "light", "background": "#111111", "show_title": False})
    watch_two = create("watch", "Watch two",
                       {"theme": "light", "background": "#222222", "show_title": True})
    theme = create("theme", "Dark sans", {"theme": "dark", "font": "sans"})

    apply(watch_one, work)
    settings = client.get(
        f"/api/library/work/{work}/appearance/watch", headers=ws.auth
    ).get_json()["settings"]
    assert settings["background"] == "#111111" and settings["show_title"] is False
    assert settings["theme"] == "light" and settings["font"] == "serif"

    apply(theme, work)
    settings = client.get(
        f"/api/library/work/{work}/appearance/watch", headers=ws.auth
    ).get_json()["settings"]
    assert settings["background"] == "#111111" and settings["show_title"] is False
    assert settings["theme"] == "dark" and settings["font"] == "sans"

    apply(watch_two, work)
    settings = client.get(
        f"/api/library/work/{work}/appearance/watch", headers=ws.auth
    ).get_json()["settings"]
    assert settings["background"] == "#222222" and settings["show_title"] is True
    assert settings["theme"] == "dark" and settings["font"] == "sans"

    assert client.delete(
        f"/api/library/work/{work}/appearance/watch", headers=ws.mut
    ).status_code == 200
    with closing(sqlite3.connect(ws.db)) as db:
        assert db.execute(
            """SELECT count(*) FROM workspace_preset_apply
               WHERE scope='work' AND target=? AND kind IN ('watch','theme')""", (work,)
        ).fetchone()[0] == 0
    fallback = client.get(
        f"/api/library/work/{work}/appearance/watch", headers=ws.auth
    ).get_json()
    assert fallback["is_default"] is True
    assert fallback["settings"]["background"] == "#f5f5ee"
    assert fallback["settings"]["theme"] == "light"

    with closing(sqlite3.connect(ws.db)) as db, db:
        db.execute(
            """INSERT INTO workspace_preset_apply(kind,scope,target,preset_id,password_hash,updated)
               VALUES('watch','work',?,?,NULL,?)""", (work, watch_two["id"], 0)
        )
    stale = client.get(
        f"/api/library/work/{work}/appearance/watch", headers=ws.auth
    ).get_json()
    assert stale["is_default"] is True
    assert stale["settings"]["background"] == "#f5f5ee"
    assert stale["settings"]["theme"] == "light"


def test_unified_presets_protected_non_default_import(workspace):
    ws = workspace
    client = ws.client

    def create(kind, name, settings, **extra):
        response = client.post(
            "/api/presets", headers=ws.mut,
            json={"kind": kind, "name": name, "settings": settings, **extra},
        )
        assert response.status_code == 201, response.get_data(as_text=True)
        return response.get_json()

    def set_default(preset, **extra):
        response = client.post(
            "/api/presets/" + preset["id"] + "/default", headers=ws.mut,
            json={"revision": preset["revision"], **extra},
        )
        assert response.status_code == 200, response.get_data(as_text=True)
        return response.get_json()

    def export(preset):
        response = client.get("/api/presets/" + preset["id"] + "/export", headers=ws.auth)
        assert response.status_code == 200, response.get_data(as_text=True)
        return response.get_json()

    def import_package(package, **extra):
        response = client.post(
            "/api/presets/import", headers=ws.mut, json=package | extra
        )
        assert response.status_code == 200, response.get_data(as_text=True)
        return response.get_json()["preset"]

    review_secret = "Import review password 2026"
    review = create(
        "review", "Import guard review", {"auto_create": False, "dark": True},
        requires_new_password=True,
    )
    review_default = set_default(review, password=review_secret)
    package = export(review_default)
    package["record"]["name"] = "Import guard review copy"
    imported_review = import_package(package, replace=False, default=False)
    assert imported_review["workspace_default"] is False
    assert imported_review["requires_new_password"] is True
    with closing(sqlite3.connect(ws.db)) as db:
        [review_hash] = db.execute("SELECT password_hash FROM review_defaults").fetchone()
    assert check_password_hash(review_hash, review_secret)
    package = export(imported_review)
    package["record"]["name"] = "IMPORT GUARD REVIEW COPY"
    updated_review = import_package(package, replace=True, default=False)
    assert updated_review["id"] == imported_review["id"]
    assert updated_review["name"] == "IMPORT GUARD REVIEW COPY"

    upload_secret = "Import upload password 2026"
    upload = create(
        "upload", "Import guard upload",
        {"visibility": "password", "embed": "disabled", "domains": [], "download": False},
        requires_new_password=True,
    )
    upload_default = set_default(upload, password=upload_secret)
    package = export(upload_default)
    package["record"]["name"] = "Import guard upload copy"
    imported_upload = import_package(package, replace=False, default=False)
    assert imported_upload["workspace_default"] is False
    assert imported_upload["requires_new_password"] is True
    with closing(sqlite3.connect(ws.db)) as db:
        [upload_hash] = db.execute(
            "SELECT password_hash FROM library_upload_defaults WHERE actor='operator'"
        ).fetchone()
    assert check_password_hash(upload_hash, upload_secret)
    package = export(imported_upload)
    package["record"]["name"] = "IMPORT GUARD UPLOAD COPY"
    updated_upload = import_package(package, replace=True, default=False)
    assert updated_upload["id"] == imported_upload["id"]
    assert updated_upload["name"] == "IMPORT GUARD UPLOAD COPY"


def test_unified_presets_update_name_case_insensitive(workspace):
    ws = workspace
    client = ws.client

    def create(kind, name, settings):
        response = client.post(
            "/api/presets", headers=ws.mut,
            json={"kind": kind, "name": name, "settings": settings},
        )
        assert response.status_code == 201, response.get_data(as_text=True)
        return response.get_json()

    def set_default(preset):
        response = client.post(
            "/api/presets/" + preset["id"] + "/default", headers=ws.mut,
            json={"revision": preset["revision"]},
        )
        assert response.status_code == 200, response.get_data(as_text=True)
        return response.get_json()

    def import_renamed(preset, name):
        package = client.get(
            "/api/presets/" + preset["id"] + "/export", headers=ws.auth
        ).get_json()
        package["record"]["name"] = name
        response = client.post(
            "/api/presets/import", headers=ws.mut, json=package | {"replace": True}
        )
        assert response.status_code == 200, response.get_data(as_text=True)
        return response.get_json()["preset"]

    watch = create("watch", "Case Watch", {"theme": "light", "background": "#112233"})
    updated_watch = import_renamed(watch, "CASE WATCH")
    assert updated_watch["id"] == watch["id"] and updated_watch["name"] == "CASE WATCH"
    second_watch = create("watch", "Second Watch", {"theme": "light", "background": "#223344"})
    renamed = client.put(
        "/api/presets/" + second_watch["id"], headers=ws.mut,
        json={"revision": second_watch["revision"], "name": "SECOND WATCH"},
    )
    assert renamed.status_code == 200, renamed.get_data(as_text=True)
    assert renamed.get_json()["name"] == "SECOND WATCH"

    registration = create(
        "registration", "Case Form", {"enabled": True, "heading": "Case heading"}
    )
    updated_registration = import_renamed(registration, "CASE FORM")
    assert updated_registration["id"] == registration["id"]
    assert updated_registration["name"] == "CASE FORM"

    case_review = create(
        "review", "Case Review", {"auto_create": False, "dark": False}
    )
    case_review = set_default(case_review)
    updated_review = import_renamed(case_review, "CASE REVIEW")
    assert updated_review["id"] == case_review["id"]
    assert updated_review["name"] == "CASE REVIEW"
    assert updated_review["workspace_default"] is True

    case_upload = create(
        "upload", "Case Upload",
        {"visibility": "private", "embed": "disabled", "domains": [], "download": False},
    )
    case_upload = set_default(case_upload)
    updated_upload = import_renamed(case_upload, "CASE UPLOAD")
    assert updated_upload["id"] == case_upload["id"]
    assert updated_upload["name"] == "CASE UPLOAD"
    assert updated_upload["workspace_default"] is True


def test_unified_presets_global_legacy_mutations_require_owner(workspace):
    ws = workspace
    client = ws.client
    work = upload_video(ws, "Owner gated work")
    admin, admin_headers = invite_admin(ws, "legacy-owner-gate@example.test")

    def rows(sql, params=()):
        with closing(sqlite3.connect(ws.db)) as db:
            return db.execute(sql, params).fetchall()

    denied_watch = admin.put(
        f"/api/library/work/{work}/appearance/watch", headers=admin_headers,
        json={"theme": "dark", "background": "#123456", "preset_name": "Admin Watch"},
    )
    assert denied_watch.status_code == 403
    assert rows("SELECT 1 FROM video_appearance_preset WHERE surface='watch' AND name='Admin Watch'") == []
    assert rows("SELECT 1 FROM workspace_preset WHERE kind='watch' AND name='Admin Watch'") == []
    allowed_watch = admin.put(
        f"/api/library/work/{work}/appearance/watch", headers=admin_headers,
        json={"theme": "dark", "background": "#123456"},
    )
    assert allowed_watch.status_code == 200, allowed_watch.get_data(as_text=True)
    saved_watch = client.put(
        f"/api/library/work/{work}/appearance/watch", headers=ws.mut,
        json={"theme": "light", "background": "#abcdef", "preset_name": "Owner Watch"},
    )
    assert saved_watch.status_code == 200, saved_watch.get_data(as_text=True)
    assert rows(
        "SELECT 1 FROM video_appearance_preset WHERE surface='watch' AND name='Owner Watch'"
    ) != []
    promoted_watch = rows(
        "SELECT id,settings FROM workspace_preset WHERE kind='watch' AND name='Owner Watch'"
    )
    assert len(promoted_watch) == 1 and json.loads(promoted_watch[0][1])["background"] == "#abcdef"
    listed_watch = client.get("/api/presets?kind=watch", headers=ws.auth)
    assert listed_watch.status_code == 200
    assert any(
        item["name"] == "Owner Watch" for item in listed_watch.get_json()["presets"]
    )

    denied_delete = admin.delete(
        "/api/library/appearance-preset/watch/Owner%20Watch", headers=admin_headers
    )
    assert denied_delete.status_code == 403
    assert rows(
        "SELECT 1 FROM video_appearance_preset WHERE surface='watch' AND name='Owner Watch'"
    ) != []
    assert rows("SELECT 1 FROM workspace_preset WHERE kind='watch' AND name='Owner Watch'") != []
    removed = client.delete(
        "/api/library/appearance-preset/watch/Owner%20Watch", headers=ws.mut
    )
    assert removed.status_code == 204
    assert rows(
        "SELECT 1 FROM video_appearance_preset WHERE surface='watch' AND name='Owner Watch'"
    ) == []
    assert rows("SELECT 1 FROM workspace_preset WHERE kind='watch' AND name='Owner Watch'") == []

    review_secret = "Owner review defaults secret 2026"
    owner_review = client.put("/api/review-defaults", headers=ws.mut, json={
        "auto_create": True, "allow_versions": True, "dark": True, "password": review_secret,
    })
    assert owner_review.status_code == 200, owner_review.get_data(as_text=True)
    legacy_hash = rows("SELECT password_hash FROM review_defaults WHERE id=1")[0][0]
    assert check_password_hash(legacy_hash, review_secret)
    review_rows = rows(
        """SELECT id,settings,requires_password FROM workspace_preset
           WHERE kind='review' AND legacy_key='review:default'"""
    )
    assert len(review_rows) == 1 and review_rows[0][2] == 1
    unified_review_id, unified_review_before = review_rows[0][0], review_rows[0][1]
    denied_review = admin.put("/api/review-defaults", headers=admin_headers, json={
        "auto_create": False, "allow_versions": False, "dark": False, "remove_password": True,
    })
    assert denied_review.status_code == 403
    assert rows("SELECT password_hash FROM review_defaults WHERE id=1")[0][0] == legacy_hash
    assert rows(
        "SELECT settings,requires_password FROM workspace_preset WHERE id=?", (unified_review_id,)
    )[0] == (unified_review_before, 1)
    owner_review_updated = client.put("/api/review-defaults", headers=ws.mut, json={
        "auto_create": False, "allow_versions": False, "dark": False,
    })
    assert owner_review_updated.status_code == 200, owner_review_updated.get_data(as_text=True)
    assert rows("SELECT password_hash FROM review_defaults WHERE id=1")[0][0] == legacy_hash
    updated_review = rows(
        "SELECT settings,requires_password FROM workspace_preset WHERE id=?", (unified_review_id,)
    )[0]
    assert updated_review[1] == 1
    assert json.loads(updated_review[0])["dark"] is False
    assert json.loads(updated_review[0])["allow_versions"] is False

    def check_registration(endpoint, label):
        current = client.get(endpoint, headers=ws.auth).get_json()
        admin_name = "Admin " + label
        denied_form = admin.put(endpoint, headers=admin_headers, json={
            "revision": current["revision"],
            "settings": current["settings"] | {"heading": admin_name},
            "preset_name": admin_name,
        })
        assert denied_form.status_code == 403, denied_form.get_data(as_text=True)
        assert rows("SELECT 1 FROM viewer_form_preset WHERE name=?", (admin_name,)) == []
        assert rows(
            "SELECT 1 FROM workspace_preset WHERE kind='registration' AND name=?", (admin_name,)
        ) == []
        assert client.get(endpoint, headers=ws.auth).get_json()["settings"]["heading"] != admin_name
        allowed_form = admin.put(endpoint, headers=admin_headers, json={
            "revision": current["revision"],
            "settings": current["settings"] | {"heading": admin_name + " per work"},
        })
        assert allowed_form.status_code == 200, allowed_form.get_data(as_text=True)
        current = client.get(endpoint, headers=ws.auth).get_json()
        owner_name = "Owner " + label
        owner_form = client.put(endpoint, headers=ws.mut, json={
            "revision": current["revision"],
            "settings": current["settings"] | {"heading": owner_name},
            "preset_name": owner_name,
        })
        assert owner_form.status_code == 200, owner_form.get_data(as_text=True)
        assert rows("SELECT 1 FROM viewer_form_preset WHERE name=?", (owner_name,)) != []
        promoted_form = rows(
            "SELECT settings FROM workspace_preset WHERE kind='registration' AND name=?", (owner_name,)
        )
        assert len(promoted_form) == 1
        assert json.loads(promoted_form[0][0])["heading"] == owner_name

    check_registration(f"/api/library/work/{work}/registration", "Video Form")
    showcase = client.post("/api/showcases", headers=ws.mut, json={})
    assert showcase.status_code == 201, showcase.get_data(as_text=True)
    check_registration(
        f"/api/showcases/{showcase.get_json()['id']}/registration", "Showcase Form"
    )
    opens = datetime.now(timezone.utc) + timedelta(days=2)
    event = client.post("/api/live-events", headers=ws.mut, json={
        "title": "Preset ownership event",
        "description": "Legacy preset ownership",
        "schedule": {
            "start": opens.strftime("%Y-%m-%dT%H:%M"),
            "end": (opens + timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M"),
            "repeat": "none", "timezone": "UTC",
        },
        "visibility": "public", "type": "live", "latency": "standard",
        "save_replay": True, "slug": "preset-ownership-event",
    })
    assert event.status_code == 201, event.get_data(as_text=True)
    check_registration(
        f"/api/live-events/{event.get_json()['id']}/registration", "Event Form"
    )

    owner_upload = client.put("/api/library/upload-defaults", headers=ws.mut, json={
        "visibility": "unlisted", "embed": "anywhere", "domains": [], "download": False,
        "upload_metadata": {"license": "cc0"},
    })
    assert owner_upload.status_code == 200, owner_upload.get_data(as_text=True)
    promoted_upload = rows(
        "SELECT settings,revision FROM workspace_preset WHERE kind='upload' AND legacy_key='upload:operator'"
    )
    assert len(promoted_upload) == 1
    assert json.loads(promoted_upload[0][0])["visibility"] == "unlisted"
    admin_upload = admin.put("/api/library/upload-defaults", headers=admin_headers, json={
        "visibility": "public", "embed": "anywhere", "domains": [], "download": True,
    })
    assert admin_upload.status_code == 200, admin_upload.get_data(as_text=True)
    assert rows(
        "SELECT settings,revision FROM workspace_preset WHERE kind='upload' AND legacy_key='upload:operator'"
    ) == promoted_upload
    assert json.loads(rows(
        "SELECT settings FROM library_upload_defaults WHERE actor='operator'"
    )[0][0])["visibility"] == "unlisted"


def test_unified_presets_get_read_only_and_writer_tolerant(workspace):
    ws = workspace
    client = ws.client
    created = client.post("/api/presets", headers=ws.mut, json={
        "kind": "watch", "name": "Read only watch",
        "settings": {"theme": "dark", "background": "#123456", "show_title": False},
    })
    assert created.status_code == 201
    uid = created.get_json()["id"]

    def snapshot():
        with closing(sqlite3.connect(ws.db)) as db:
            return (
                db.execute(
                    """SELECT id,kind,name,settings,revision,legacy_key,
                              requires_password,created,updated
                       FROM workspace_preset ORDER BY id"""
                ).fetchall(),
                db.execute(
                    "SELECT kind,preset_id,password_hash,updated FROM workspace_preset_default ORDER BY kind"
                ).fetchall(),
                db.execute(
                    """SELECT kind,scope,target,preset_id,password_hash,updated
                       FROM workspace_preset_apply ORDER BY kind,scope,target"""
                ).fetchall(),
            )

    before = snapshot()
    with closing(sqlite3.connect(ws.db)) as db, db:
        db.execute(
            "INSERT INTO video_appearance_preset(surface,name,settings) VALUES('watch',?,?)",
            ("Direct Legacy Watch", json.dumps({"theme": "light", "background": "#654321"})),
        )
    for path in ("/api/presets", "/api/presets?kind=watch", f"/api/presets/{uid}",
                 f"/api/presets/{uid}/export"):
        response = client.get(path, headers=ws.auth)
        assert response.status_code == 200, response.get_data(as_text=True)
    assert snapshot() == before
    listed = client.get("/api/presets?kind=watch", headers=ws.auth).get_json()["presets"]
    assert all(item["name"] != "Direct Legacy Watch" for item in listed)

    lock = sqlite3.connect(ws.db, timeout=30)
    lock.execute("PRAGMA busy_timeout=30000")
    lock.execute("BEGIN IMMEDIATE")
    results = {}

    def run_gets():
        try:
            reader = ws.app.test_client()
            for key, path in (
                ("list", "/api/presets"),
                ("detail", f"/api/presets/{uid}"),
                ("export", f"/api/presets/{uid}/export"),
            ):
                results[key] = reader.get(path, headers=ws.auth).status_code
        except BaseException as error:
            results["error"] = repr(error)

    worker = threading.Thread(target=run_gets, daemon=True)
    try:
        worker.start()
        worker.join(8)
        finished = not worker.is_alive()
    finally:
        lock.rollback()
        lock.close()
    worker.join(35)
    assert finished, "Preset GETs must not wait for an active SQLite writer"
    assert results == {"list": 200, "detail": 200, "export": 200}, results
    assert snapshot() == before


def test_unified_presets_startup_backfill_existing_legacy_rows(workspace):
    ws = workspace
    watch_settings = json.dumps({"theme": "dark", "background": "#224466"})
    form_settings = json.dumps({"enabled": True, "heading": "Pre-existing registration"})
    review_settings_json = json.dumps({
        "auto_create": True, "allow_versions": False, "allow_download": False,
        "show_other_videos": False, "allow_comment": True, "allow_status": True,
        "allow_resolved": True, "dark": True, "logo": None, "lifetime_seconds": 3600,
    })
    upload_settings_json = json.dumps({
        "visibility": "unlisted", "embed": "anywhere", "domains": [], "download": False,
    })
    with closing(sqlite3.connect(ws.db)) as db, db:
        db.execute(
            "INSERT INTO video_appearance_preset(surface,name,settings) VALUES('watch',?,?)",
            ("Pre-existing watch", watch_settings),
        )
        db.execute(
            "INSERT INTO viewer_form_preset(name,settings) VALUES(?,?)",
            ("Pre-existing form", form_settings),
        )
        db.execute("INSERT INTO review_defaults VALUES(1,?,?)", (review_settings_json, "stored-hash"))
        db.execute(
            "INSERT INTO library_upload_defaults VALUES(?,?,?)",
            ("operator", upload_settings_json, None),
        )

    assert ws.client.get("/api/presets?kind=watch", headers=ws.auth).get_json()["presets"] == []
    with ExitStack() as cleanup:
        second = institution.create_app(ws.root, ws.db, secrets.token_urlsafe(32), "Station")
        for name, stop in second.extensions.items():
            if name.startswith("stop_") and callable(stop):
                cleanup.callback(stop)
    with closing(sqlite3.connect(ws.db)) as db:
        watch_row = db.execute(
            "SELECT settings FROM workspace_preset WHERE kind='watch' AND name='Pre-existing watch'"
        ).fetchone()
        assert watch_row is not None and json.loads(watch_row[0])["background"] == "#224466"
        form_row = db.execute(
            "SELECT settings FROM workspace_preset WHERE kind='registration' AND name='Pre-existing form'"
        ).fetchone()
        assert form_row is not None and json.loads(form_row[0])["heading"] == "Pre-existing registration"
        review_row = db.execute(
            "SELECT requires_password FROM workspace_preset WHERE kind='review' AND legacy_key='review:default'"
        ).fetchone()
        assert review_row is not None and review_row[0] == 1
        upload_row = db.execute(
            "SELECT settings FROM workspace_preset WHERE kind='upload' AND legacy_key='upload:operator'"
        ).fetchone()
        assert upload_row is not None and json.loads(upload_row[0])["visibility"] == "unlisted"
    listed = ws.client.get("/api/presets?kind=watch", headers=ws.auth).get_json()["presets"]
    assert any(item["name"] == "Pre-existing watch" for item in listed)


def test_unified_presets_legacy_review_defaults_preserve_password(workspace):
    ws = workspace
    client = ws.client
    work = upload_video(ws, "Legacy review default protection")
    review = client.post("/api/presets", headers=ws.mut, json={
        "kind": "review", "name": "Protected workspace review",
        "requires_new_password": True,
        "settings": {"auto_create": True, "allow_versions": True, "dark": True},
    })
    assert review.status_code == 201
    review = review.get_json()
    secret = "Unified review default secret 2026"
    defaulted = client.post(f"/api/presets/{review['id']}/default", headers=ws.mut, json={
        "revision": review["revision"], "password": secret,
    })
    assert defaulted.status_code == 200, defaulted.get_data(as_text=True)
    applied = client.post(f"/api/presets/{review['id']}/apply", headers=ws.mut, json={
        "revision": defaulted.get_json()["revision"], "scope": "work", "target": work,
        "password": "Applied review secret 2026",
    })
    assert applied.status_code == 200, applied.get_data(as_text=True)

    def snapshot():
        with closing(sqlite3.connect(ws.db)) as db:
            legacy = db.execute("SELECT password_hash FROM review_defaults WHERE id=1").fetchone()[0]
            unified_default = db.execute(
                """SELECT d.password_hash,p.requires_password FROM workspace_preset_default d
                   JOIN workspace_preset p ON p.id=d.preset_id WHERE d.kind='review'"""
            ).fetchone()
            apply_hash = db.execute(
                """SELECT password_hash FROM workspace_preset_apply
                   WHERE kind='review' AND scope='work' AND target=?""", (work,)
            ).fetchone()[0]
        return legacy, unified_default, apply_hash

    protected = snapshot()
    assert check_password_hash(protected[0], secret)
    assert check_password_hash(protected[1][0], secret) and protected[1][1] == 1
    assert check_password_hash(protected[2], "Applied review secret 2026")

    for blank in ("", "   ", None):
        response = client.put("/api/review-defaults", headers=ws.mut, json={
            "auto_create": True, "allow_versions": True, "dark": False, "password": blank,
        })
        assert response.status_code == 200, response.get_data(as_text=True)
        assert response.get_json()["password"] is True
        assert snapshot() == protected

    conflict = client.put("/api/review-defaults", headers=ws.mut, json={
        "remove_password": True, "password": "Replacement review secret 2026",
    })
    assert conflict.status_code == 400
    assert snapshot() == protected

    removed = client.put("/api/review-defaults", headers=ws.mut, json={"remove_password": True})
    assert removed.status_code == 200, removed.get_data(as_text=True)
    assert removed.get_json()["password"] is False
    assert snapshot() == (None, (None, 0), None)

    spaced = "  Spaced legacy review secret  "
    replaced = client.put("/api/review-defaults", headers=ws.mut, json={"password": spaced})
    assert replaced.status_code == 200, replaced.get_data(as_text=True)
    after = snapshot()
    assert check_password_hash(after[0], spaced)
    assert not check_password_hash(after[0], spaced.strip())
    assert check_password_hash(after[1][0], spaced) and after[1][1] == 1
    assert check_password_hash(after[2], spaced)


def test_unified_presets_review_link_password_removal_is_explicit(workspace):
    ws = workspace
    client = ws.client
    folder = create_folder(ws, "Link password folder")
    work = upload_video(ws, "Link password work", folder)
    secret = "Inherited review default secret 2026"
    defaults = client.put("/api/review-defaults", headers=ws.mut, json={
        "auto_create": False, "allow_versions": True, "password": secret,
    })
    assert defaults.status_code == 200, defaults.get_data(as_text=True)

    def create(path, body):
        response = client.post(path, headers=ws.mut, json=body)
        assert response.status_code == 201, response.get_data(as_text=True)
        return response.get_json()

    def db_hash(link_id):
        with closing(sqlite3.connect(ws.db)) as db:
            return db.execute(
                "SELECT password_hash FROM review_link WHERE id=?", (link_id,)
            ).fetchone()[0]

    inherited = create(
        f"/api/library/work/{work}/review-links", {"name": "Blank inherits", "password": ""}
    )
    assert inherited["password"] is True and check_password_hash(db_hash(inherited["id"]), secret)
    null_link = create(
        f"/api/library/work/{work}/review-links", {"name": "Null inherits", "password": None}
    )
    assert null_link["password"] is True and check_password_hash(db_hash(null_link["id"]), secret)
    whitespace = create(
        f"/api/library/work/{work}/review-links",
        {"name": "Whitespace inherits", "password": "   "},
    )
    assert whitespace["password"] is True and check_password_hash(db_hash(whitespace["id"]), secret)
    folder_link = create(
        f"/api/library/folders/{folder}/review-links",
        {"name": "Folder blank inherits", "password": ""},
    )
    assert folder_link["password"] is True and check_password_hash(db_hash(folder_link["id"]), secret)
    removed_link = create(
        f"/api/library/work/{work}/review-links",
        {"name": "Explicit removal", "remove_password": True},
    )
    assert removed_link["password"] is False and db_hash(removed_link["id"]) is None
    folder_removed = create(
        f"/api/library/folders/{folder}/review-links",
        {"name": "Folder explicit removal", "remove_password": True},
    )
    assert folder_removed["password"] is False and db_hash(folder_removed["id"]) is None

    def update_body(link, extra):
        return {
            "name": link["name"], "expires": link["expires"],
            "allow_download": bool(link["allow_download"]),
            "allow_versions": bool(link["allow_versions"]),
            "allow_comment": link["allow_comment"],
            "allow_status": link["allow_status"],
            "allow_resolved": link["allow_resolved"],
            "dark": link["dark"], "show_other_videos": link["show_other_videos"],
            "logo": link["logo"],
        } | extra

    original_hash = db_hash(inherited["id"])
    for empty in ("", "   ", None):
        saved = client.put(
            f"/api/library/work/{work}/review-links/{inherited['id']}",
            headers=ws.mut, json=update_body(inherited, {"password": empty}),
        )
        assert saved.status_code == 200, saved.get_data(as_text=True)
        assert saved.get_json()["password"] is True
        assert db_hash(inherited["id"]) == original_hash
    conflict = client.put(
        f"/api/library/work/{work}/review-links/{inherited['id']}",
        headers=ws.mut,
        json=update_body(inherited, {"remove_password": True, "password": "Conflict password"}),
    )
    assert conflict.status_code == 400
    assert db_hash(inherited["id"]) == original_hash
    cleared = client.put(
        f"/api/library/work/{work}/review-links/{inherited['id']}",
        headers=ws.mut, json=update_body(inherited, {"remove_password": True}),
    )
    assert cleared.status_code == 200, cleared.get_data(as_text=True)
    assert cleared.get_json()["password"] is False and db_hash(inherited["id"]) is None

    no_name = create(
        f"/api/library/work/{work}/review-links",
        {"name": "No name update", "password": "Initial no-name password"},
    )
    kept = client.put(
        f"/api/library/work/{work}/review-links/{no_name['id']}",
        headers=ws.mut, json={"enabled": False, "password": ""},
    )
    assert kept.status_code == 200 and kept.get_json()["password"] is True
    assert check_password_hash(db_hash(no_name["id"]), "Initial no-name password")
    rotated = client.put(
        f"/api/library/work/{work}/review-links/{no_name['id']}",
        headers=ws.mut, json={"enabled": True, "password": "Rotated no-name password"},
    )
    assert rotated.status_code == 200 and rotated.get_json()["password"] is True
    assert check_password_hash(db_hash(no_name["id"]), "Rotated no-name password")
    cleared_no_name = client.put(
        f"/api/library/work/{work}/review-links/{no_name['id']}",
        headers=ws.mut, json={"enabled": True, "remove_password": True},
    )
    assert cleared_no_name.status_code == 200 and cleared_no_name.get_json()["password"] is False
    assert db_hash(no_name["id"]) is None
    conflict_no_name = client.put(
        f"/api/library/work/{work}/review-links/{no_name['id']}",
        headers=ws.mut, json={"remove_password": True, "password": "Conflict password"},
    )
    assert conflict_no_name.status_code == 400 and db_hash(no_name["id"]) is None


def test_unified_presets_whitespace_passwords_and_privacy_preservation(workspace):
    ws = workspace
    client = ws.client
    work = upload_video(ws, "Whitespace password work")
    work_privacy = f"/api/library/work/{work}/privacy"
    base = {"visibility": "password", "embed": "anywhere", "domains": [], "download": False}
    spaced = "  spaced privacy phrase  "

    rejected = client.put(work_privacy, headers=ws.mut, json=base | {"password": "   "})
    assert rejected.status_code == 400
    saved = client.put(work_privacy, headers=ws.mut, json=base | {"password": spaced})
    assert saved.status_code == 200, saved.get_data(as_text=True)
    with closing(sqlite3.connect(ws.db)) as db:
        first_hash = db.execute(
            "SELECT password_hash FROM library_privacy WHERE work=?", (work,)
        ).fetchone()[0]
    assert check_password_hash(first_hash, spaced)
    assert not check_password_hash(first_hash, spaced.strip())
    for empty in ("", "   ", None):
        kept = client.put(work_privacy, headers=ws.mut, json=base | {"password": empty})
        assert kept.status_code == 200, kept.get_data(as_text=True)
        with closing(sqlite3.connect(ws.db)) as db:
            assert db.execute(
                "SELECT password_hash FROM library_privacy WHERE work=?", (work,)
            ).fetchone()[0] == first_hash
    replaced = client.put(
        work_privacy, headers=ws.mut, json=base | {"password": "Second privacy phrase"}
    )
    assert replaced.status_code == 200
    with closing(sqlite3.connect(ws.db)) as db:
        second_hash = db.execute(
            "SELECT password_hash FROM library_privacy WHERE work=?", (work,)
        ).fetchone()[0]
    assert check_password_hash(second_hash, "Second privacy phrase")

    defaults_body = {"visibility": "password", "embed": "disabled", "domains": [], "download": False}
    rejected_defaults = client.put(
        "/api/library/upload-defaults", headers=ws.mut, json=defaults_body | {"password": "   "}
    )
    assert rejected_defaults.status_code == 400
    saved_defaults = client.put(
        "/api/library/upload-defaults", headers=ws.mut, json=defaults_body | {"password": spaced}
    )
    assert saved_defaults.status_code == 200, saved_defaults.get_data(as_text=True)
    with closing(sqlite3.connect(ws.db)) as db:
        upload_hash = db.execute(
            "SELECT password_hash FROM library_upload_defaults WHERE actor='operator'"
        ).fetchone()[0]
    assert check_password_hash(upload_hash, spaced)
    for empty in ("", "   ", None):
        kept = client.put(
            "/api/library/upload-defaults", headers=ws.mut,
            json=defaults_body | {"password": empty},
        )
        assert kept.status_code == 200, kept.get_data(as_text=True)
        with closing(sqlite3.connect(ws.db)) as db:
            assert db.execute(
                "SELECT password_hash FROM library_upload_defaults WHERE actor='operator'"
            ).fetchone()[0] == upload_hash
    spaced_upload = "  second upload password  "
    replaced_defaults = client.put(
        "/api/library/upload-defaults", headers=ws.mut,
        json=defaults_body | {"password": spaced_upload},
    )
    assert replaced_defaults.status_code == 200
    with closing(sqlite3.connect(ws.db)) as db:
        new_upload_hash = db.execute(
            "SELECT password_hash FROM library_upload_defaults WHERE actor='operator'"
        ).fetchone()[0]
    assert check_password_hash(new_upload_hash, spaced_upload)
    assert not check_password_hash(new_upload_hash, spaced_upload.strip())

    review = client.post("/api/presets", headers=ws.mut, json={
        "kind": "review", "name": "Whitespace guard review",
        "requires_new_password": True, "settings": {"auto_create": False, "dark": True},
    })
    assert review.status_code == 201
    review = review.get_json()
    spaced_review = "  unified spaced review password  "
    defaulted = client.post(f"/api/presets/{review['id']}/default", headers=ws.mut, json={
        "revision": review["revision"], "password": spaced_review,
    })
    assert defaulted.status_code == 200, defaulted.get_data(as_text=True)
    review_revision = defaulted.get_json()["revision"]
    with closing(sqlite3.connect(ws.db)) as db:
        unified_hash = db.execute("SELECT password_hash FROM review_defaults WHERE id=1").fetchone()[0]
    assert check_password_hash(unified_hash, spaced_review)
    assert not check_password_hash(unified_hash, spaced_review.strip())
    for action, body in (
        ("default", {"revision": review_revision, "password": "   "}),
        ("apply", {"revision": review_revision, "scope": "work", "target": work,
                   "password": "   "}),
    ):
        denied = client.post(f"/api/presets/{review['id']}/{action}", headers=ws.mut, json=body)
        assert denied.status_code == 400, denied.get_data(as_text=True)
    denied_update = client.put(
        f"/api/presets/{review['id']}", headers=ws.mut,
        json={"revision": review_revision, "password": "   "},
    )
    assert denied_update.status_code == 400
    with closing(sqlite3.connect(ws.db)) as db:
        assert db.execute("SELECT password_hash FROM review_defaults WHERE id=1").fetchone()[0] == unified_hash

    upload = client.post("/api/presets", headers=ws.mut, json={
        "kind": "upload", "name": "Whitespace guard upload", "requires_new_password": True,
        "settings": {"visibility": "password", "embed": "disabled", "domains": [], "download": False},
    })
    assert upload.status_code == 201
    upload = upload.get_json()
    spaced_preset = "  spaced upload preset  "
    defaulted = client.post(f"/api/presets/{upload['id']}/default", headers=ws.mut, json={
        "revision": upload["revision"], "password": spaced_preset,
    })
    assert defaulted.status_code == 200, defaulted.get_data(as_text=True)
    upload_revision = defaulted.get_json()["revision"]
    with closing(sqlite3.connect(ws.db)) as db:
        preset_hash = db.execute(
            "SELECT password_hash FROM library_upload_defaults WHERE actor='operator'"
        ).fetchone()[0]
    assert check_password_hash(preset_hash, spaced_preset)
    for action, body in (
        ("default", {"revision": upload_revision, "password": "   "}),
        ("apply", {"revision": upload_revision, "scope": "work", "target": work,
                   "password": "   "}),
    ):
        denied = client.post(f"/api/presets/{upload['id']}/{action}", headers=ws.mut, json=body)
        assert denied.status_code == 400, denied.get_data(as_text=True)
    denied_upload_update = client.put(
        f"/api/presets/{upload['id']}", headers=ws.mut,
        json={"revision": upload_revision, "password": "   "},
    )
    assert denied_upload_update.status_code == 400
    with closing(sqlite3.connect(ws.db)) as db:
        assert db.execute(
            "SELECT password_hash FROM library_upload_defaults WHERE actor='operator'"
        ).fetchone()[0] == preset_hash


def test_unified_presets_vimeo_replacement_whitespace_password(workspace):
    ws = workspace
    client = ws.client
    manifest_path = ws.root / "manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    future = time.time() + 3600
    source_links = [
        {
            "id": "protected-source", "name": "Protected source", "enabled": True,
            "expires": future, "needs_password": True,
            "allow_download": True, "allow_versions": False,
            "allow_comment": True, "allow_status": True, "allow_resolved": True,
            "dark": True, "show_other_videos": False,
        },
        {
            "id": "open-source", "name": "Open source", "enabled": True,
            "expires": future, "needs_password": False,
            "allow_download": False, "allow_versions": False,
            "allow_comment": True, "allow_status": True, "allow_resolved": True,
            "dark": False, "show_other_videos": False,
        },
    ]
    manifest["works"].append({
        "id": "vimeo-spacing-work",
        "title": "Vimeo spacing work",
        "provider": "vimeo",
        "asset_type": "video",
        "files": [],
        "source_review": {"state": "available", "status": None, "links": source_links},
    })
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
    endpoint = "/api/library/work/vimeo-spacing-work/vimeo-review-links/"
    for empty in ("", "   "):
        denied = client.post(
            endpoint + "protected-source", headers=ws.mut, json={"password": empty}
        )
        assert denied.status_code == 400, denied.get_data(as_text=True)
    spaced = "  spaced replacement password  "
    created = client.post(
        endpoint + "protected-source", headers=ws.mut, json={"password": spaced}
    )
    assert created.status_code == 201, created.get_data(as_text=True)
    link = created.get_json()
    assert link["password"] is True
    with closing(sqlite3.connect(ws.db)) as db:
        [hash_value] = db.execute(
            "SELECT password_hash FROM review_link WHERE id=?", (link["id"],)
        ).fetchone()
    assert check_password_hash(hash_value, spaced)
    assert not check_password_hash(hash_value, spaced.strip())
    defaulted = client.put("/api/review-defaults", headers=ws.mut, json={
        "password": "Workspace replacement default secret",
    })
    assert defaulted.status_code == 200, defaulted.get_data(as_text=True)
    open_replacement = client.post(
        endpoint + "open-source", headers=ws.mut, json={"password": ""}
    )
    assert open_replacement.status_code == 201, open_replacement.get_data(as_text=True)
    assert open_replacement.get_json()["password"] is False
    with closing(sqlite3.connect(ws.db)) as db:
        assert db.execute(
            "SELECT password_hash FROM review_link WHERE id=?",
            (open_replacement.get_json()["id"],),
        ).fetchone()[0] is None


def test_unified_presets_appearance_inheritance_symmetric(workspace):
    ws = workspace
    client = ws.client
    parent = create_folder(ws, "Theme parent")
    child = create_folder(ws, "Watch child", parent)
    child_work = upload_video(ws, "Inherited watch child", child)
    default_branch = create_folder(ws, "Default theme branch")
    default_work = upload_video(ws, "Default theme work", default_branch)

    def create(kind, name, settings):
        response = client.post(
            "/api/presets", headers=ws.mut,
            json={"kind": kind, "name": name, "settings": settings},
        )
        assert response.status_code == 201, response.get_data(as_text=True)
        return response.get_json()

    def apply(preset, scope, target):
        response = client.post(
            f"/api/presets/{preset['id']}/apply", headers=ws.mut,
            json={"revision": preset["revision"], "scope": scope, "target": target},
        )
        assert response.status_code == 200, response.get_data(as_text=True)

    def appearance(uid):
        response = client.get(f"/api/library/work/{uid}/appearance/watch", headers=ws.auth)
        assert response.status_code == 200, response.get_data(as_text=True)
        return response.get_json()

    watch = create("watch", "Child watch", {
        "theme": "light", "background": "#222222", "show_title": True,
    })
    parent_theme = create("theme", "Parent theme", {
        "theme": "dark", "background": "#666666", "font": "sans",
    })
    apply(watch, "folder", child)
    apply(parent_theme, "folder", parent)
    inherited = appearance(child_work)
    assert inherited["is_default"] is True
    assert (
        inherited["settings"]["theme"], inherited["settings"]["background"],
        inherited["settings"]["font"], inherited["settings"]["show_title"],
    ) == ("dark", "#666666", "sans", True)

    updated_theme = client.put(
        f"/api/presets/{parent_theme['id']}", headers=ws.mut,
        json={"revision": parent_theme["revision"],
              "settings": {"theme": "dark", "background": "#777777", "font": "mono"}},
    )
    assert updated_theme.status_code == 200, updated_theme.get_data(as_text=True)
    changed = appearance(child_work)
    assert (changed["settings"]["background"], changed["settings"]["font"]) == ("#777777", "mono")
    assert changed["settings"]["show_title"] is True

    default_theme = create("theme", "Workspace default theme", {
        "theme": "dark", "background": "#555555", "font": "serif",
    })
    defaulted = client.post(
        f"/api/presets/{default_theme['id']}/default", headers=ws.mut,
        json={"revision": default_theme["revision"]},
    )
    assert defaulted.status_code == 200, defaulted.get_data(as_text=True)
    apply(watch, "folder", default_branch)
    default_inherited = appearance(default_work)
    assert (
        default_inherited["settings"]["theme"], default_inherited["settings"]["background"],
        default_inherited["settings"]["font"], default_inherited["settings"]["show_title"],
    ) == ("dark", "#555555", "serif", True)

    work_watch = create("watch", "Work watch", {
        "theme": "light", "background": "#333333", "show_title": False,
    })
    apply(work_watch, "work", default_work)
    snapshotted = appearance(default_work)
    assert snapshotted["is_default"] is False
    assert (snapshotted["settings"]["theme"], snapshotted["settings"]["background"],
            snapshotted["settings"]["show_title"]) == ("dark", "#555555", False)
    with closing(sqlite3.connect(ws.db)) as db:
        assert db.execute(
            "SELECT count(*) FROM video_appearance WHERE work=? AND surface='watch'", (default_work,)
        ).fetchone()[0] == 1

    changed_default = client.put(
        f"/api/presets/{default_theme['id']}", headers=ws.mut,
        json={"revision": defaulted.get_json()["revision"],
              "settings": {"theme": "dark", "background": "#444444", "font": "serif"}},
    )
    assert changed_default.status_code == 200, changed_default.get_data(as_text=True)
    assert appearance(default_work)["settings"]["background"] == "#555555"
    sibling = upload_video(ws, "Inherited sibling", default_branch)
    assert appearance(sibling)["settings"]["background"] == "#444444"
    cleared = client.delete(f"/api/library/work/{default_work}/appearance/watch", headers=ws.mut)
    assert cleared.status_code == 200
    assert appearance(default_work)["settings"]["background"] == "#444444"


def test_unified_presets_upload_theme_selector_includes_unified_themes(workspace):
    ws = workspace
    client = ws.client
    folder = create_folder(ws, "Theme selector folder")
    work = upload_video(ws, "Seed theme selector", folder)
    for surface, name, values in (
        ("watch", "Legacy Only", {"theme": "light", "background": "#112233", "font": "sans"}),
        ("watch", "Shared Theme", {"theme": "light", "background": "#223344"}),
        ("embed", "Embed Layout", {"show_title": True}),
    ):
        response = client.put(
            f"/api/library/work/{work}/appearance/{surface}", headers=ws.mut,
            json=values | {"preset_name": name},
        )
        assert response.status_code == 200, response.get_data(as_text=True)
    for name, settings in (
        ("Shared Theme", {"theme": "dark", "background": "#334455"}),
        ("Unified Theme", {"theme": "dark", "background": "#445566", "font": "mono"}),
    ):
        response = client.post(
            "/api/presets", headers=ws.mut,
            json={"kind": "theme", "name": name, "settings": settings},
        )
        assert response.status_code == 201, response.get_data(as_text=True)

    expected = ["Legacy Only", "Shared Theme", "Unified Theme"]
    defaults = client.get("/api/library/upload-defaults", headers=ws.auth)
    assert defaults.status_code == 200
    presets = defaults.get_json()["appearance_presets"]
    assert presets["theme"] == expected
    assert presets["watch"] == ["Legacy Only", "Shared Theme"]
    assert presets["embed"] == ["Embed Layout"]

    precedence = client.put("/api/library/upload-defaults", headers=ws.mut, json={
        "visibility": "public", "embed": "anywhere", "domains": [], "download": False,
        "upload_metadata": {"theme_preset": "Shared Theme"},
    })
    assert precedence.status_code == 200, precedence.get_data(as_text=True)
    precedence_work = upload_video(ws, "Legacy theme precedence")
    precedence_settings = client.get(
        f"/api/library/work/{precedence_work}/appearance/watch", headers=ws.auth
    ).get_json()["settings"]
    assert (precedence_settings["theme"], precedence_settings["background"]) == ("light", "#223344")

    alternate = client.post("/api/presets", headers=ws.mut, json={
        "kind": "theme", "name": "Upload Defaults Theme",
        "settings": {"theme": "light", "background": "#556677"},
    })
    assert alternate.status_code == 201, alternate.get_data(as_text=True)
    saved = client.put("/api/library/upload-defaults", headers=ws.mut, json={
        "visibility": "public", "embed": "anywhere", "domains": [], "download": False,
        "upload_metadata": {"theme_preset": "Upload Defaults Theme"},
    })
    assert saved.status_code == 200, saved.get_data(as_text=True)
    assert saved.get_json()["upload_metadata"]["theme_preset"] == "Upload Defaults Theme"

    folder_response = client.put(
        f"/api/library/folders/{folder}/privacy", headers=ws.mut,
        json={"upload_metadata": {"theme_preset": "Unified Theme"}},
    )
    assert folder_response.status_code == 200, folder_response.get_data(as_text=True)
    folder_view = client.get(f"/api/library/folders/{folder}/privacy", headers=ws.auth)
    assert folder_view.status_code == 200
    assert folder_view.get_json()["appearance_presets"]["theme"] == expected + ["Upload Defaults Theme"]
    assert folder_view.get_json()["upload_metadata"]["theme_preset"] == "Unified Theme"

    uploaded = upload_video(ws, "Unified theme upload", folder)
    applied = client.get(f"/api/library/work/{uploaded}/appearance/watch", headers=ws.auth)
    assert applied.status_code == 200
    settings = applied.get_json()["settings"]
    assert (settings["theme"], settings["background"], settings["font"]) == ("dark", "#445566", "mono")


def test_unified_presets_institution_export_includes_custom_fonts(workspace):
    ws = workspace
    client = ws.client
    font = FIXTURE_FONT.read_bytes()
    digest = hashlib.sha256(font).hexdigest()
    with closing(sqlite3.connect(ws.db)) as db, db:
        db.execute("INSERT INTO team_brand_font VALUES(?,?,?)", (digest, "font/ttf", font))

    theme = client.post("/api/presets", headers=ws.mut, json={
        "kind": "theme", "name": "Font theme",
        "settings": {"theme": "dark", "background": "#123456", "custom_font": digest},
    })
    assert theme.status_code == 201, theme.get_data(as_text=True)
    theme = theme.get_json()
    watch = client.post("/api/presets", headers=ws.mut, json={
        "kind": "watch", "name": "Font watch",
        "settings": {"theme": "light", "background": "#654321", "custom_font": digest},
    })
    assert watch.status_code == 201, watch.get_data(as_text=True)
    work = upload_video(ws, "Legacy font work")
    legacy = client.put(
        f"/api/library/work/{work}/appearance/watch", headers=ws.mut,
        json={"theme": "dark", "background": "#224466", "custom_font": digest,
              "preset_name": "Legacy Font Watch"},
    )
    assert legacy.status_code == 200, legacy.get_data(as_text=True)

    target = ws.tmp / "font-export"
    export(ws.root, ws.db, target)
    rights = json.loads((target / "rights-and-routes.json").read_text(encoding="utf-8"))
    entry = rights["preset_fonts"][digest]
    assert entry == {"path": f"preset-fonts/{digest}.ttf", "mime": "font/ttf"}
    assert (target / entry["path"]).read_bytes() == font
    checksums = json.loads((target / "SHA256.json").read_text(encoding="utf-8"))
    assert checksums[entry["path"]] == digest

    package = client.get(f"/api/presets/{theme['id']}/export", headers=ws.auth)
    assert package.status_code == 200, package.get_data(as_text=True)
    package = package.get_json()
    asset = package["assets"]["custom_font"]
    assert asset["sha256"] == digest and base64.b64decode(asset["data"]) == font
    tampered = json.loads(json.dumps(package))
    tampered["assets"]["custom_font"]["data"] = base64.b64encode(b"not the font").decode()
    tampered["record"]["name"] = "Tampered font theme"
    rejected = client.post("/api/presets/import", headers=ws.mut, json=tampered)
    assert rejected.status_code == 400 and "checksum" in rejected.get_data(as_text=True)
    with closing(sqlite3.connect(ws.db)) as db, db:
        db.execute("DELETE FROM team_brand_font WHERE digest=?", (digest,))
    package["record"]["name"] = "Restored font theme"
    restored = client.post("/api/presets/import", headers=ws.mut, json=package)
    assert restored.status_code == 200, restored.get_data(as_text=True)
    assert restored.get_json()["preset"]["settings"]["custom_font"] == digest
    with closing(sqlite3.connect(ws.db)) as db:
        stored = db.execute(
            "SELECT mime,content FROM team_brand_font WHERE digest=?", (digest,)
        ).fetchone()
    assert stored == ("font/ttf", font)

    with closing(sqlite3.connect(ws.db)) as db, db:
        db.execute("UPDATE team_brand_font SET content=? WHERE digest=?", (b"corrupt", digest))
    failed = ws.tmp / "font-export-failed"
    with pytest.raises(ValueError, match="Preset font verification failed"):
        export(ws.root, ws.db, failed)
    assert not failed.exists()


def test_unified_presets_idle_owner_registration_preset_save(workspace):
    ws = workspace
    showcase = ws.client.post("/api/showcases", headers=ws.mut, json={})
    assert showcase.status_code == 201, showcase.get_data(as_text=True)
    showcase_id = showcase.get_json()["id"]
    owner, owner_headers, admin, admin_headers = idle_team_sessions(ws)
    endpoint = f"/api/showcases/{showcase_id}/registration"
    form = owner.get(endpoint, headers=owner_headers)
    assert form.status_code == 200, form.get_data(as_text=True)
    form = form.get_json()

    admin_name = "Idle admin registration"
    started = time.monotonic()
    denied = admin.put(endpoint, headers=admin_headers, json={
        "revision": form["revision"],
        "settings": form["settings"] | {"heading": admin_name},
        "preset_name": admin_name,
    })
    elapsed = time.monotonic() - started
    assert denied.status_code == 403, denied.get_data(as_text=True)
    assert elapsed < 8
    with closing(sqlite3.connect(ws.db)) as db:
        assert db.execute(
            "SELECT 1 FROM viewer_form_preset WHERE name=?", (admin_name,)
        ).fetchone() is None
        assert db.execute(
            "SELECT 1 FROM workspace_preset WHERE kind='registration' AND name=?",
            (admin_name,),
        ).fetchone() is None

    owner_name = "Idle owner registration"
    started = time.monotonic()
    saved = owner.put(endpoint, headers=owner_headers, json={
        "revision": form["revision"],
        "settings": form["settings"] | {"heading": owner_name},
        "preset_name": owner_name,
    })
    elapsed = time.monotonic() - started
    assert saved.status_code == 200, saved.get_data(as_text=True)
    assert elapsed < 8
    with closing(sqlite3.connect(ws.db)) as db:
        assert db.execute(
            "SELECT 1 FROM viewer_form_preset WHERE name=?", (owner_name,)
        ).fetchone() is not None
        promoted = db.execute(
            "SELECT settings FROM workspace_preset WHERE kind='registration' AND name=?",
            (owner_name,),
        ).fetchone()
    assert promoted is not None and json.loads(promoted[0])["heading"] == owner_name


def test_unified_presets_idle_owner_gets_are_read_only_and_writer_tolerant(workspace):
    ws = workspace
    created = ws.client.post("/api/presets", headers=ws.mut, json={
        "kind": "watch", "name": "Idle read only watch",
        "settings": {"theme": "dark", "background": "#123456", "show_title": False},
    })
    assert created.status_code == 201, created.get_data(as_text=True)
    uid = created.get_json()["id"]
    owner, owner_headers, admin, admin_headers = idle_team_sessions(ws)
    before_sessions = team_session_snapshot(ws)
    before_presets = workspace_preset_snapshot(ws)

    lock = sqlite3.connect(ws.db, timeout=30)
    lock.execute("PRAGMA busy_timeout=30000")
    lock.execute("BEGIN IMMEDIATE")
    results = {}

    def run_gets():
        try:
            for key, client, headers, path in (
                ("list", owner, owner_headers, "/api/presets"),
                ("watch", owner, owner_headers, "/api/presets?kind=watch"),
                ("detail", owner, owner_headers, f"/api/presets/{uid}"),
                ("export", owner, owner_headers, f"/api/presets/{uid}/export"),
                ("denied", admin, admin_headers, "/api/presets"),
            ):
                results[key] = client.get(path, headers=headers).status_code
        except BaseException as error:
            results["error"] = repr(error)

    worker = threading.Thread(target=run_gets, daemon=True)
    started = time.monotonic()
    try:
        worker.start()
        worker.join(8)
        finished = not worker.is_alive()
        elapsed = time.monotonic() - started
    finally:
        lock.rollback()
        lock.close()
    worker.join(35)
    assert finished, "Preset GETs must not wait for an active SQLite writer"
    assert elapsed < 8
    assert results == {
        "list": 200, "watch": 200, "detail": 200, "export": 200, "denied": 403,
    }, results
    assert team_session_snapshot(ws) == before_sessions
    assert workspace_preset_snapshot(ws) == before_presets


def test_unified_presets_startup_backfill_advances_and_cleans_stale(workspace):
    ws = workspace
    watch_settings = json.dumps({"theme": "dark", "background": "#224466"})
    form_settings = json.dumps({"enabled": True, "heading": "Pending registration"})
    upload_settings = json.dumps({
        "visibility": "unlisted", "embed": "anywhere", "domains": [], "download": False,
    })
    owner_id = uuid.uuid4().hex
    admin_id = uuid.uuid4().hex
    with closing(sqlite3.connect(ws.db)) as db, db:
        db.executemany(
            "INSERT INTO video_appearance_preset(surface,name,settings) VALUES('watch',?,?)",
            [(f"000 Invalid watch {index:02d}", "{" if index % 2 == 0 else "[]")
             for index in range(25)] + [("   ", watch_settings), ("\t\n", watch_settings)],
        )
        db.executemany(
            "INSERT INTO video_appearance_preset(surface,name,settings) VALUES('watch',?,?)",
            [(f"Watch {index:04d}", watch_settings) for index in range(2001)],
        )
        db.execute(
            "INSERT INTO viewer_form_preset(name,settings) VALUES(?,?)",
            ("000 Invalid form", "{"),
        )
        db.execute(
            "INSERT INTO viewer_form_preset(name,settings) VALUES(?,?)",
            ("Pending registration", form_settings),
        )
        db.executemany(
            """INSERT INTO team_member(id,email,name,role,password_hash,joined,removed)
               VALUES(?,?,?,?,?,?,NULL)""",
            [
                (owner_id, "pending-owner@example.test", "Pending owner", "owner", "unused", 0.0),
                (admin_id, "pending-admin@example.test", "Pending admin", "admin", "unused", 0.0),
            ],
        )
        db.executemany(
            "INSERT OR REPLACE INTO library_upload_defaults VALUES(?,?,NULL)",
            [(actor, upload_settings) for actor in (
                "operator", "team:" + owner_id, "team:" + admin_id,
            )],
        )

    def restart():
        with ExitStack() as cleanup:
            second = institution.create_app(
                ws.root, ws.db, secrets.token_urlsafe(32), "Station"
            )
            for name, stop in second.extensions.items():
                if name.startswith("stop_") and callable(stop):
                    cleanup.callback(stop)

    restart()
    with closing(sqlite3.connect(ws.db)) as db:
        watches = {row[0] for row in db.execute(
            "SELECT name FROM workspace_preset WHERE kind='watch'"
        )}
        assert len(watches) == 2000
        assert {"Watch 0000", "Watch 1999"} <= watches
        assert "Watch 2000" not in watches
        assert db.execute(
            """SELECT 1 FROM workspace_preset
               WHERE kind='registration' AND name='Pending registration'"""
        ).fetchone() is not None
        upload_keys = dict(db.execute(
            """SELECT legacy_key,count(*) FROM workspace_preset
               WHERE kind='upload' GROUP BY legacy_key"""
        ).fetchall())
        assert upload_keys == {
            "upload:operator": 1, f"upload:team:{owner_id}": 1,
        }

    stale_id = "z" * 32
    with closing(sqlite3.connect(ws.db)) as db, db:
        db.execute(
            """INSERT INTO workspace_preset(id,kind,name,settings,revision,legacy_key,
                   requires_password,created,updated) VALUES(?,?,?,?,?,?,?,?,?)""",
            (stale_id, "watch", "Removed legacy watch", watch_settings, "stale",
             "appearance:watch:Removed legacy", 0, 0.0, 0.0),
        )

    restart()
    with closing(sqlite3.connect(ws.db)) as db:
        watches = {row[0] for row in db.execute(
            "SELECT name FROM workspace_preset WHERE kind='watch'"
        )}
        assert watches == {f"Watch {index:04d}" for index in range(2001)}
        assert db.execute(
            "SELECT 1 FROM workspace_preset WHERE id=?", (stale_id,)
        ).fetchone() is None
        upload_keys = dict(db.execute(
            """SELECT legacy_key,count(*) FROM workspace_preset
               WHERE kind='upload' GROUP BY legacy_key"""
        ).fetchall())
        assert upload_keys == {
            "upload:operator": 1, f"upload:team:{owner_id}": 1,
        }
        assert db.execute(
            """SELECT count(*) FROM workspace_preset
               WHERE kind='registration' AND name='Pending registration'"""
        ).fetchone()[0] == 1


def test_unified_presets_startup_backfill_skips_malformed_registration_objects(workspace):
    ws = workspace
    valid_settings = json.dumps({"enabled": True, "heading": "Valid registration"})
    malformed = [
        ("000 Broken appearance number", {"enabled": True, "appearance": 5}),
        ("001 Broken appearance null", {"enabled": True, "appearance": None}),
        ("002 Broken appearance list", {"enabled": True, "appearance": []}),
        ("003 Broken fields", {"enabled": True, "fields": {"type": "text"}}),
        ("004 Broken translations", {"enabled": True, "translations": ["fr"]}),
        ("005 Broken heading", {"enabled": True, "heading": 5}),
        ("006 Broken field entry", {"enabled": True, "fields": [
            {"id": "field_bad", "type": "text", "label": 5, "required": False},
        ]}),
    ]
    with closing(sqlite3.connect(ws.db)) as db, db:
        db.executemany(
            "INSERT INTO viewer_form_preset(name,settings) VALUES(?,?)",
            [(name, json.dumps(settings)) for name, settings in malformed],
        )
        db.executemany(
            "INSERT INTO viewer_form_preset(name,settings) VALUES(?,?)",
            [(f"Registration {index:04d}", valid_settings) for index in range(2001)],
        )

    def restart():
        with ExitStack() as cleanup:
            second = institution.create_app(
                ws.root, ws.db, secrets.token_urlsafe(32), "Station"
            )
            for name, stop in second.extensions.items():
                if name.startswith("stop_") and callable(stop):
                    cleanup.callback(stop)

    restart()
    with closing(sqlite3.connect(ws.db)) as db:
        names = {row[0] for row in db.execute(
            "SELECT name FROM workspace_preset WHERE kind='registration'"
        )}
    assert names == {f"Registration {index:04d}" for index in range(2000)}

    restart()
    with closing(sqlite3.connect(ws.db)) as db:
        names = {row[0] for row in db.execute(
            "SELECT name FROM workspace_preset WHERE kind='registration'"
        )}
        stored = db.execute(
            """SELECT settings FROM workspace_preset
               WHERE kind='registration' AND name='Registration 2000'"""
        ).fetchone()
    assert names == {f"Registration {index:04d}" for index in range(2001)}
    assert stored is not None
    normalized = json.loads(stored[0])
    assert normalized["enabled"] is True
    assert normalized["heading"] == "Valid registration"

    rejected = ws.client.post("/api/presets", headers=ws.mut, json={
        "kind": "registration",
        "name": "Rejected malformed appearance",
        "settings": {"enabled": True, "heading": "Invalid", "appearance": 5},
    })
    assert rejected.status_code == 400, rejected.get_data(as_text=True)


def test_unified_presets_backfill_and_api_accept_event_registration_labels(workspace):
    ws = workspace
    long_label = ("Event label " + "x" * 500)[:500]
    assert len(long_label) == 500
    event_settings = library_registration.validation(library_registration.configured({
        "enabled": True,
        "heading": "Event form with long labels",
        "description": "Audience notes",
        "first_name": "optional",
        "last_name": "off",
        "fields": [
            {"id": "field_description", "type": "description", "label": long_label},
            {"id": "field_question", "type": "text", "label": long_label, "required": True},
            {"id": "field_consent", "type": "checkbox", "label": long_label},
        ],
        "attendance_analytics": False,
        "layout": "steps",
    }), "event")
    assert event_settings["attendance_analytics"] is False
    labels = [entry["label"] for entry in event_settings["fields"]]
    assert labels == [long_label, long_label, long_label]

    with closing(sqlite3.connect(ws.db)) as db, db:
        db.row_factory = sqlite3.Row
        db.execute(
            "INSERT INTO viewer_form_preset(name,settings) VALUES(?,?)",
            ("Event long labels", json.dumps(event_settings)),
        )
        unified_presets.backfill_legacy(db)
        backed_up = db.execute(
            """SELECT settings FROM workspace_preset
               WHERE kind='registration' AND name='Event long labels'"""
        ).fetchone()
    assert backed_up is not None
    assert json.loads(backed_up["settings"]) == event_settings

    created = ws.client.post("/api/presets", headers=ws.mut, json={
        "kind": "registration",
        "name": "Event long labels API",
        "settings": event_settings,
    })
    assert created.status_code == 201, created.get_data(as_text=True)
    created_preset = created.get_json()
    assert created_preset["settings"]["attendance_analytics"] is False
    assert [entry["label"] for entry in created_preset["settings"]["fields"]] == labels

    updated = ws.client.put(
        "/api/presets/" + created_preset["id"], headers=ws.mut,
        json={
            "revision": created_preset["revision"],
            "settings": event_settings | {"heading": "Updated event registration"},
        },
    )
    assert updated.status_code == 200, updated.get_data(as_text=True)
    updated_preset = updated.get_json()
    assert updated_preset["settings"]["heading"] == "Updated event registration"
    assert updated_preset["settings"]["attendance_analytics"] is False
    assert [entry["label"] for entry in updated_preset["settings"]["fields"]] == labels

    exported = ws.client.get(
        "/api/presets/" + created_preset["id"] + "/export", headers=ws.auth
    )
    assert exported.status_code == 200, exported.get_data(as_text=True)
    package = exported.get_json()
    package["record"]["name"] = "Event long labels imported"
    imported = ws.client.post("/api/presets/import", headers=ws.mut, json=package)
    assert imported.status_code == 200, imported.get_data(as_text=True)
    imported_preset = imported.get_json()["preset"]
    assert imported_preset["settings"]["attendance_analytics"] is False
    assert [entry["label"] for entry in imported_preset["settings"]["fields"]] == labels
    fetched = ws.client.get("/api/presets/" + imported_preset["id"], headers=ws.auth)
    assert fetched.status_code == 200, fetched.get_data(as_text=True)
    assert fetched.get_json()["settings"] == imported_preset["settings"]


def test_legacy_registration_export_import_accepts_event_long_labels(workspace):
    ws = workspace
    long_label = ("Legacy event label " + "x" * 500)[:500]
    assert len(long_label) == 500
    event_settings = library_registration.validation(library_registration.configured({
        "enabled": True,
        "heading": "Legacy event registration",
        "fields": [
            {"id": "field_question", "type": "text", "label": long_label, "required": True},
        ],
        "attendance_analytics": False,
    }), "event")
    assert event_settings["attendance_analytics"] is False
    assert event_settings["fields"][0]["label"] == long_label

    with closing(sqlite3.connect(ws.db)) as db, db:
        db.execute(
            "INSERT INTO viewer_form_preset(name,settings) VALUES(?,?)",
            ("Legacy event long labels", json.dumps(event_settings)),
        )

    exported = ws.client.get(
        "/api/team/presets/export",
        headers=ws.auth,
        query_string={"kind": "viewer_form_preset", "name": "Legacy event long labels"},
    )
    assert exported.status_code == 200, exported.get_data(as_text=True)
    package = exported.get_json()
    assert package["record"]["settings"]["attendance_analytics"] is False
    assert package["record"]["settings"]["fields"][0]["label"] == long_label
    package["record"]["name"] = "Legacy event long labels imported"

    imported = ws.client.post("/api/team/presets/import", headers=ws.mut, json=package)
    assert imported.status_code == 200, imported.get_data(as_text=True)
    with closing(sqlite3.connect(ws.db)) as db:
        row = db.execute(
            "SELECT settings FROM viewer_form_preset WHERE name=?",
            ("Legacy event long labels imported",),
        ).fetchone()
    assert row is not None
    saved = json.loads(row[0])
    assert saved["attendance_analytics"] is False
    assert saved["fields"][0]["label"] == long_label
    listed = ws.client.get("/api/presets?kind=registration", headers=ws.auth).get_json()["presets"]
    unified = next(
        (preset for preset in listed if preset["name"] == "Legacy event long labels imported"), None
    )
    assert unified is not None
    assert unified["settings"]["attendance_analytics"] is False
    assert unified["settings"]["fields"][0]["label"] == long_label

    rejected_package = json.loads(json.dumps(package))
    rejected_package["record"]["name"] = "Legacy event both invalid"
    rejected_package["record"]["settings"].update(timing="during", time_seconds=30)
    rejected = ws.client.post("/api/team/presets/import", headers=ws.mut, json=rejected_package)
    assert rejected.status_code == 422, rejected.get_data(as_text=True)
    assert "Enter a field label of up to 240 characters." in rejected.get_data(as_text=True)
    with closing(sqlite3.connect(ws.db)) as db:
        assert db.execute(
            "SELECT 1 FROM viewer_form_preset WHERE name=?", ("Legacy event both invalid",)
        ).fetchone() is None


def test_unified_presets_owner_sync_survives_deeply_nested_legacy_json(workspace):
    ws = workspace
    deep_json = "[" * 5000 + "]" * 5000
    watch_settings = json.dumps({"theme": "dark", "background": "#224466"})
    form_settings = json.dumps({"enabled": True, "heading": "Valid deep sync form"})
    with closing(sqlite3.connect(ws.db)) as db, db:
        db.row_factory = sqlite3.Row
        db.executemany(
            "INSERT INTO video_appearance_preset(surface,name,settings) VALUES('watch',?,?)",
            [("000 Deep watch", deep_json), ("Valid watch", watch_settings)],
        )
        db.executemany(
            "INSERT INTO viewer_form_preset(name,settings) VALUES(?,?)",
            [("000 Deep form", deep_json), ("Valid deep form", form_settings)],
        )
        unified_presets.sync_from_legacy(db, "operator")
        rows = db.execute(
            "SELECT kind,name FROM workspace_preset ORDER BY kind,name"
        ).fetchall()
    assert [(row["kind"], row["name"]) for row in rows] == [
        ("registration", "Valid deep form"),
        ("watch", "Valid watch"),
    ]


def test_unified_presets_deep_legacy_review_defaults_survive_sync_backfill_and_startup(workspace):
    ws = workspace
    deep_json = "[" * 5000 + "]" * 5000
    with closing(sqlite3.connect(ws.db)) as db, db:
        db.row_factory = sqlite3.Row
        assert db.execute("SELECT json_valid(?)", (deep_json,)).fetchone()[0] == 0
        db.execute("INSERT INTO review_defaults VALUES(1,?,?)", (deep_json, "stored-hash"))
        unified_presets.sync_from_legacy(db, "operator")
        synced = db.execute(
            """SELECT legacy_key,requires_password FROM workspace_preset
               WHERE kind='review' AND legacy_key='review:default'"""
        ).fetchone()
        assert synced is not None
        assert synced["requires_password"] == 1

        db.execute("DELETE FROM workspace_preset_default WHERE kind='review'")
        db.execute("DELETE FROM workspace_preset_apply WHERE kind='review'")
        db.execute("DELETE FROM workspace_preset WHERE kind='review'")
        unified_presets.backfill_legacy(db)
        backed = db.execute(
            """SELECT legacy_key,requires_password FROM workspace_preset
               WHERE kind='review' AND legacy_key='review:default'"""
        ).fetchone()
        assert backed is not None
        assert backed["requires_password"] == 1

        db.execute("DELETE FROM workspace_preset_default WHERE kind='review'")
        db.execute("DELETE FROM workspace_preset_apply WHERE kind='review'")
        db.execute("DELETE FROM workspace_preset WHERE kind='review'")

    with ExitStack() as cleanup:
        second = institution.create_app(ws.root, ws.db, secrets.token_urlsafe(32), "Station")
        for name, stop in second.extensions.items():
            if name.startswith("stop_") and callable(stop):
                cleanup.callback(stop)

    with closing(sqlite3.connect(ws.db)) as db:
        db.row_factory = sqlite3.Row
        started = db.execute(
            """SELECT legacy_key,requires_password FROM workspace_preset
               WHERE kind='review' AND legacy_key='review:default'"""
        ).fetchone()
        assert started is not None
        assert started["requires_password"] == 1


def test_unified_presets_deep_legacy_upload_defaults_survive_sync_backfill_and_startup(workspace):
    ws = workspace
    deep_json = "[" * 5000 + "]" * 5000
    with closing(sqlite3.connect(ws.db)) as db, db:
        db.row_factory = sqlite3.Row
        assert db.execute("SELECT json_valid(?)", (deep_json,)).fetchone()[0] == 0
        db.execute(
            "INSERT INTO library_upload_defaults VALUES(?,?,?)",
            ("operator", deep_json, "stored-hash"),
        )
        unified_presets.sync_from_legacy(db, "operator")
        synced = db.execute(
            """SELECT legacy_key,requires_password FROM workspace_preset
               WHERE kind='upload' AND legacy_key='upload:operator'"""
        ).fetchone()
        assert synced is not None
        assert synced["requires_password"] == 1

        db.execute("DELETE FROM workspace_preset_default WHERE kind='upload'")
        db.execute("DELETE FROM workspace_preset_apply WHERE kind='upload'")
        db.execute("DELETE FROM workspace_preset WHERE kind='upload'")
        unified_presets.backfill_legacy(db)
        backed = db.execute(
            """SELECT legacy_key,requires_password FROM workspace_preset
               WHERE kind='upload' AND legacy_key='upload:operator'"""
        ).fetchone()
        assert backed is not None
        assert backed["requires_password"] == 1

        db.execute("DELETE FROM workspace_preset_default WHERE kind='upload'")
        db.execute("DELETE FROM workspace_preset_apply WHERE kind='upload'")
        db.execute("DELETE FROM workspace_preset WHERE kind='upload'")

    with ExitStack() as cleanup:
        second = institution.create_app(ws.root, ws.db, secrets.token_urlsafe(32), "Station")
        for name, stop in second.extensions.items():
            if name.startswith("stop_") and callable(stop):
                cleanup.callback(stop)

    with closing(sqlite3.connect(ws.db)) as db:
        db.row_factory = sqlite3.Row
        started = db.execute(
            """SELECT legacy_key,requires_password FROM workspace_preset
               WHERE kind='upload' AND legacy_key='upload:operator'"""
        ).fetchone()
        assert started is not None
        assert started["requires_password"] == 1


def test_unified_presets_deep_legacy_upload_guards_skip_corrupt_rows(workspace):
    ws = workspace
    deep_json = "[" * 5000 + "]" * 5000
    watch = ws.client.post("/api/presets", headers=ws.mut, json={
        "kind": "watch",
        "name": "Deep guard watch",
        "settings": {"theme": "dark", "background": "#224466"},
    })
    assert watch.status_code == 201, watch.get_data(as_text=True)
    watch = watch.get_json()
    deep_id = uuid.uuid4().hex
    with closing(sqlite3.connect(ws.db)) as db, db:
        db.row_factory = sqlite3.Row
        db.execute(
            "INSERT INTO library_folder_upload_metadata VALUES(?,?)",
            ("folder-deep-guard", deep_json),
        )
        db.execute(
            """INSERT INTO workspace_preset(id,kind,name,settings,revision,legacy_key,
                   requires_password,created,updated) VALUES(?,?,?,?,?,?,?,?,?)""",
            (deep_id, "upload", "Deep guard upload", deep_json, "stale", None, 0, 0.0, 0.0),
        )
        db.execute(
            "INSERT INTO library_upload_defaults VALUES(?,?,NULL)",
            ("team:deep-guard", deep_json),
        )
        unified_presets.reconcile_withdrawn_upload_modes(db, {"password"})

    deleted = ws.client.delete(
        f"/api/presets/{watch['id']}",
        headers=ws.mut,
        json={"revision": watch["revision"]},
    )
    assert deleted.status_code == 204, deleted.get_data(as_text=True)
    with closing(sqlite3.connect(ws.db)) as db:
        db.row_factory = sqlite3.Row
        assert db.execute(
            "SELECT settings FROM workspace_preset WHERE id=?", (deep_id,)
        ).fetchone()["settings"] == deep_json
        assert db.execute(
            "SELECT settings FROM library_folder_upload_metadata WHERE folder=?",
            ("folder-deep-guard",),
        ).fetchone()["settings"] == deep_json
        assert db.execute(
            "SELECT settings FROM library_upload_defaults WHERE actor=?",
            ("team:deep-guard",),
        ).fetchone()["settings"] == deep_json


def test_unified_presets_deep_parsed_json_api_inputs_are_rejected(workspace):
    ws = workspace
    deep_arrays = {
        depth: "[" * depth + "]" * depth for depth in (1000, 1100, 1200, 1500)
    }
    for depth, deep_array in deep_arrays.items():
        deep_settings = '{"theme":"dark","background":"#224466","logo":' + deep_array + "}"
        create_raw = (
            '{"kind":"watch","name":"Deep parsed watch ' + str(depth) + '","settings":'
            + deep_settings + "}"
        )
        assert isinstance(json.loads(create_raw), dict)
        created = ws.client.post(
            "/api/presets", headers=ws.mut, data=create_raw, content_type="application/json"
        )
        assert created.status_code == 400, created.get_data(as_text=True)
    unparseable = "[" * 5000 + "]" * 5000
    for endpoint, raw in (
        (
            "/api/presets",
            '{"kind":"watch","name":"Deep unparseable watch","settings":' + unparseable + "}",
        ),
        (
            "/api/presets/import",
            '{"kind":"watch","replace":false,"record":{"name":"Deep unparseable watch",'
            '"settings":' + unparseable + "}}",
        ),
        (
            "/api/team/presets/import",
            '{"kind":"video_appearance_preset","replace":false,"record":{"surface":"watch",'
            '"name":"Deep unparseable appearance","settings":' + unparseable + "}}",
        ),
        (
            "/api/team/presets/appearance",
            '{"kind":"video_appearance_preset","replace":false,"record":{"surface":"watch",'
            '"name":"Deep unparseable appearance","settings":' + unparseable + "}}",
        ),
    ):
        response = ws.client.post(
            endpoint, headers=ws.mut, data=raw, content_type="application/json"
        )
        assert response.status_code == 400, response.get_data(as_text=True)
    deep_settings = '{"theme":"dark","background":"#224466","logo":' + deep_arrays[1500] + "}"

    base = ws.client.post("/api/presets", headers=ws.mut, json={
        "kind": "watch", "name": "Shallow watch",
        "settings": {"theme": "dark", "background": "#224466"},
    })
    assert base.status_code == 201, base.get_data(as_text=True)
    base = base.get_json()
    base_settings = base["settings"]
    update_raw = (
        '{"revision":' + json.dumps(base["revision"]) + ',"settings":' + deep_settings + "}"
    )
    assert isinstance(json.loads(update_raw), dict)
    updated = ws.client.put(
        f"/api/presets/{base['id']}", headers=ws.mut,
        data=update_raw, content_type="application/json",
    )
    assert updated.status_code == 400, updated.get_data(as_text=True)

    import_raw = (
        '{"kind":"watch","replace":false,"record":{"name":"Deep imported watch","settings":'
        + deep_settings + "}}"
    )
    assert isinstance(json.loads(import_raw), dict)
    imported = ws.client.post(
        "/api/presets/import", headers=ws.mut, data=import_raw, content_type="application/json"
    )
    assert imported.status_code == 400, imported.get_data(as_text=True)

    portable_raw = (
        '{"kind":"video_appearance_preset","replace":false,"record":{"surface":"watch",'
        '"name":"Deep portable appearance","settings":' + deep_settings + "}}"
    )
    assert isinstance(json.loads(portable_raw), dict)
    for endpoint in ("/api/team/presets/import", "/api/team/presets/appearance"):
        response = ws.client.post(
            endpoint, headers=ws.mut, data=portable_raw, content_type="application/json"
        )
        assert response.status_code == 400, response.get_data(as_text=True)

    with closing(sqlite3.connect(ws.db)) as db:
        stored = db.execute(
            "SELECT settings,revision FROM workspace_preset WHERE id=?", (base["id"],)
        ).fetchone()
        assert stored[1] == base["revision"]
        assert json.loads(stored[0]) == base_settings
        for name in (
            *(f"Deep parsed watch {depth}" for depth in deep_arrays),
            "Deep unparseable watch", "Deep unparseable appearance",
            "Deep imported watch", "Deep portable appearance",
        ):
            assert db.execute(
                "SELECT 1 FROM workspace_preset WHERE name=?", (name,)
            ).fetchone() is None
            assert db.execute(
                "SELECT 1 FROM video_appearance_preset WHERE name=?", (name,)
            ).fetchone() is None


def test_unified_presets_deep_parsed_legacy_reads_and_promotion_stay_available(workspace):
    ws = workspace
    client = ws.client
    nested = {depth: "[" * depth + "]" * depth for depth in (1000, 1100, 1200, 1500)}
    deep_watch = '{"theme":"dark","background":"#224466","logo":' + nested[1500] + "}"
    deep_form = '{"enabled":true,"heading":"Deep form","appearance":{"logo":' + nested[1000] + "}}"
    deep_review = '{"auto_create":true,"dark":true,"logo":' + nested[1200] + "}"
    deep_upload = (
        '{"visibility":"public","embed":"domains","domains":[' + nested[1500] + '],'
        '"download":true,"upload_metadata":{"embed_preset":' + nested[1100] + "}}"
    )
    deep_preset = (
        '{"visibility":"public","embed":"disabled","domains":[],"download":false,'
        '"upload_metadata":{"embed_preset":' + nested[1200] + "}}"
    )
    for raw in (deep_watch, deep_form, deep_review, deep_upload, deep_preset):
        assert isinstance(json.loads(raw), dict)

    work = upload_video(ws, "Deep legacy read work")
    folder = create_folder(ws, "Deep legacy folder")
    opens = datetime.now(timezone.utc) + timedelta(days=2)
    event = client.post("/api/live-events", headers=ws.mut, json={
        "title": "Deep legacy read event",
        "schedule": {
            "start": opens.strftime("%Y-%m-%dT%H:%M"),
            "end": (opens + timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M"),
            "repeat": "none", "timezone": "UTC",
        },
        "visibility": "public", "type": "live", "latency": "standard",
        "save_replay": True, "slug": "deep-legacy-read-event",
    })
    assert event.status_code == 201, event.get_data(as_text=True)
    event_id = event.get_json()["id"]
    shallow = client.post("/api/presets", headers=ws.mut, json={
        "kind": "watch", "name": "Shallow watch",
        "settings": {"theme": "dark", "background": "#224466"},
    })
    assert shallow.status_code == 201, shallow.get_data(as_text=True)
    deep_id = uuid.uuid4().hex
    with closing(sqlite3.connect(ws.db)) as db, db:
        db.execute("INSERT INTO video_appearance_preset VALUES('watch','DeepAppearance',?)", (deep_watch,))
        db.execute("INSERT INTO viewer_form_preset VALUES('DeepRegistration',?)", (deep_form,))
        db.execute("INSERT OR REPLACE INTO review_defaults VALUES(1,?,?)", (deep_review, "stored-hash"))
        db.execute(
            "INSERT OR REPLACE INTO library_upload_defaults VALUES('operator',?,?)",
            (deep_upload, "stored-hash"),
        )
        db.execute("INSERT INTO video_appearance VALUES(?,'watch',?)", (work, deep_watch))
        db.execute(
            "INSERT INTO viewer_form VALUES('video',?,'deep-revision',?)", (work, deep_form)
        )
        db.execute(
            "INSERT INTO viewer_form VALUES('event',?,'deep-revision',?)", (event_id, deep_form)
        )
        db.execute("INSERT INTO library_folder_upload_metadata VALUES(?,?)", (folder, deep_form))
        db.execute("INSERT INTO library_folder_privacy(folder,settings,password_hash) VALUES(?,?,NULL)", (folder, deep_watch))
        db.execute(
            """INSERT INTO workspace_preset(id,kind,name,settings,revision,legacy_key,
               requires_password,created,updated) VALUES(?,?,?,?,?,?,?,?,?)""",
            (deep_id, "upload", "Deep stored upload", deep_preset, "deep-revision", None, 0, 0.0, 0.0),
        )

    review_defaults = client.get("/api/review-defaults", headers=ws.auth)
    assert review_defaults.status_code == 200, review_defaults.get_data(as_text=True)
    review_defaults = review_defaults.get_json()
    assert review_defaults["logo"] is None
    assert review_defaults["auto_create"] is False and review_defaults["dark"] is False
    assert review_defaults["lifetime_seconds"] == review_settings.LIFETIME
    assert review_defaults["password"] is True

    upload_defaults = client.get("/api/library/upload-defaults", headers=ws.auth)
    assert upload_defaults.status_code == 200, upload_defaults.get_data(as_text=True)
    upload_defaults = upload_defaults.get_json()
    assert upload_defaults["visibility"] == "private"
    assert upload_defaults["embed"] == "disabled" and upload_defaults["domains"] == []
    assert upload_defaults["upload_metadata"] == {} and upload_defaults["has_password"] is True

    video_form = client.get(f"/api/library/work/{work}/registration", headers=ws.auth)
    assert video_form.status_code == 200, video_form.get_data(as_text=True)
    assert video_form.get_json()["presets"] == {}
    event_form = client.get(f"/api/live-events/{event_id}/registration", headers=ws.auth)
    assert event_form.status_code == 200, event_form.get_data(as_text=True)
    assert event_form.get_json()["presets"] == {}

    appearance = client.get(f"/api/library/work/{work}/appearance/watch", headers=ws.auth)
    assert appearance.status_code == 200, appearance.get_data(as_text=True)
    appearance = appearance.get_json()
    assert appearance["is_default"] is True
    assert "DeepAppearance" not in [preset["name"] for preset in appearance["presets"]]

    folder_privacy = client.get(f"/api/library/folders/{folder}/privacy", headers=ws.auth)
    assert folder_privacy.status_code == 200, folder_privacy.get_data(as_text=True)
    folder_privacy = folder_privacy.get_json()
    assert folder_privacy["settings"] is None
    assert folder_privacy["upload_metadata"] == {}
    assert folder_privacy["effective_upload_metadata"] == {}

    legacy_exports = (
        {"kind": "video_appearance_preset", "surface": "watch", "name": "DeepAppearance"},
        {"kind": "viewer_form_preset", "name": "DeepRegistration"},
        {"kind": "review_defaults"},
        {"kind": "library_upload_defaults"},
        {"surface": "watch", "name": "DeepAppearance"},
    )
    for index, query in enumerate(legacy_exports):
        endpoint = "/api/team/presets/appearance" if index == 4 else "/api/team/presets/export"
        exported = client.get(endpoint, headers=ws.auth, query_string=query)
        assert exported.status_code == 200, exported.get_data(as_text=True)

    listed = client.get("/api/presets", headers=ws.auth)
    assert listed.status_code == 200, listed.get_data(as_text=True)
    deep_listed = next(preset for preset in listed.get_json()["presets"] if preset["id"] == deep_id)
    assert deep_listed["settings"] == {}
    detail = client.get(f"/api/presets/{deep_id}", headers=ws.auth)
    assert detail.status_code == 200, detail.get_data(as_text=True)
    assert detail.get_json()["settings"] == {}
    exported = client.get(f"/api/presets/{deep_id}/export", headers=ws.auth)
    assert exported.status_code == 200, exported.get_data(as_text=True)
    assert exported.get_json()["record"]["settings"] == {}

    with closing(sqlite3.connect(ws.db)) as db, db:
        db.row_factory = sqlite3.Row
        unified_presets.sync_from_legacy(db, "operator")

    for kind in ("review", "upload"):
        listed = client.get(f"/api/presets?kind={kind}", headers=ws.auth)
        assert listed.status_code == 200, listed.get_data(as_text=True)
        for preset in listed.get_json()["presets"]:
            exported = client.get(f"/api/presets/{preset['id']}/export", headers=ws.auth)
            assert exported.status_code == 200, exported.get_data(as_text=True)
    review_presets = client.get("/api/presets?kind=review", headers=ws.auth).get_json()["presets"]
    assert len(review_presets) == 1
    assert review_presets[0]["name"] == "Workspace review defaults"
    assert review_presets[0]["settings"] == review_settings.DEFAULTS
    assert review_presets[0]["requires_new_password"] is True
    upload_presets = client.get("/api/presets?kind=upload", headers=ws.auth).get_json()["presets"]
    promoted_upload = next(
        preset for preset in upload_presets if preset["name"] == "Workspace upload defaults"
    )
    assert promoted_upload["settings"] == {
        "visibility": "private", "embed": "disabled", "domains": [], "download": False,
    }
    assert promoted_upload["requires_new_password"] is True


def test_unified_presets_institution_export_skips_deep_parsed_rows(workspace):
    ws = workspace
    nested = {depth: "[" * depth + "]" * depth for depth in (1000, 1100, 1200, 1500)}
    parsed_deep = '{"theme":"dark","background":"#224466","logo":' + nested[1200] + "}"
    parsed_deep_upload = '{"visibility":"public","embed":"disabled","logo":' + nested[1500] + "}"
    parsed_deep_registration = (
        '{"enabled":true,"heading":"Deep","appearance":{"logo":' + nested[1000] + "}}"
    )
    unparseable_deep = "[" * 5000 + "]" * 5000
    for raw in (parsed_deep, parsed_deep_upload, parsed_deep_registration):
        assert isinstance(json.loads(raw), dict)
    with closing(sqlite3.connect(ws.db)) as db, db:
        db.execute(
            "INSERT INTO video_appearance_preset VALUES('watch','Valid appearance',?)",
            (json.dumps({"theme": "dark", "background": "#224466"}),),
        )
        db.execute(
            "INSERT INTO viewer_form_preset VALUES('Valid registration',?)",
            (json.dumps({"enabled": True, "heading": "Valid export form"}),),
        )
        db.execute(
            "INSERT INTO library_upload_defaults VALUES('operator',?,NULL)",
            (json.dumps({"visibility": "private", "embed": "disabled", "domains": [], "download": False}),),
        )
        db.execute(
            """INSERT INTO workspace_preset(id,kind,name,settings,revision,legacy_key,
               requires_password,created,updated) VALUES(?,?,?,?,?,?,?,?,?)""",
            (uuid.uuid4().hex, "watch", "Valid workspace watch",
             json.dumps({"theme": "dark", "background": "#224466",
                         "password": "workspace-secret-marker",
                         "details": {"password_hash": "nested-secret-marker"}}),
             "valid", None, 0, 0.0, 0.0),
        )
        db.execute(
            """INSERT INTO workspace_preset(id,kind,name,settings,revision,legacy_key,
               requires_password,created,updated) VALUES(?,?,?,?,?,?,?,?,?)""",
            (uuid.uuid4().hex, "upload", "Deep parsed export", parsed_deep_upload,
             "deep-parsed", None, 0, 0.0, 0.0),
        )
        db.execute("INSERT OR REPLACE INTO review_defaults VALUES(1,?,NULL)", (parsed_deep_registration,))
        db.execute("INSERT INTO video_appearance_preset VALUES('watch','Deep parsed appearance',?)", (parsed_deep,))
        db.execute("INSERT INTO video_appearance_preset VALUES('watch','Unparseable appearance',?)", (unparseable_deep,))
        db.execute("INSERT INTO viewer_form_preset VALUES('Deep parsed registration',?)", (parsed_deep_registration,))
        db.execute("INSERT INTO viewer_form_preset VALUES('Unparseable registration',?)", (unparseable_deep,))
        db.execute("INSERT OR REPLACE INTO library_upload_defaults VALUES('deep-actor',?,NULL)", (parsed_deep_upload,))
        db.execute("INSERT INTO library_upload_defaults VALUES('unparseable-actor',?,NULL)", (unparseable_deep,))

    target = ws.tmp / "deep-preset-export"
    export(ws.root, ws.db, target)
    raw = (target / "rights-and-routes.json").read_text(encoding="utf-8")
    rights = json.loads(raw)
    assert "workspace-secret-marker" not in raw and "nested-secret-marker" not in raw
    assert rights["workspace_preset"][0]["settings"] == {
        "theme": "dark", "background": "#224466", "details": {},
    }
    assert [row["name"] for row in rights["workspace_preset"]] == ["Valid workspace watch"]
    assert [row["name"] for row in rights["video_appearance_preset"]] == ["Valid appearance"]
    assert [row["name"] for row in rights["viewer_form_preset"]] == ["Valid registration"]
    assert rights["review_defaults"] == []
    assert [row["actor"] for row in rights["library_upload_defaults"]] == ["operator"]


def test_unified_presets_registration_image_references_must_be_strings(workspace):
    ws = workspace
    malformed = [
        ("Broken logo list", {"enabled": True, "heading": "Broken logo list",
                              "appearance": {"logo": [1]}}),
        ("Broken logo number", {"enabled": True, "heading": "Broken logo number",
                                "appearance": {"logo": 7}}),
        ("Broken background object", {
            "enabled": True, "heading": "Broken background object",
            "appearance": {"background_image": {"digest": "missing"}},
        }),
    ]
    with closing(sqlite3.connect(ws.db)) as db, db:
        db.row_factory = sqlite3.Row
        db.executemany(
            "INSERT INTO viewer_form_preset(name,settings) VALUES(?,?)",
            [(name, json.dumps(settings)) for name, settings in malformed],
        )
        unified_presets.backfill_legacy(db)
        assert db.execute(
            "SELECT count(*) FROM workspace_preset WHERE kind='registration'"
        ).fetchone()[0] == 0
        assert library_appearance.brand_image(db, [1]) is None
        assert library_appearance.brand_image(db, {"digest": "missing"}) is None
        assert library_appearance.brand_image(db, 7) is None
        form = library_registration.configured({
            "enabled": True,
            "heading": "Unsafe legacy image",
            "appearance": {"logo": [1], "background_image": {"digest": "missing"}},
        })
        with ws.app.test_request_context("/"):
            rendered = library_registration.presentation(db, form)
        assert rendered["logo_src"] is None
        assert rendered["background_src"] is None


def test_unified_presets_sharing_policy_withdrawal_resets_upload_presets(workspace):
    ws = workspace
    admin, admin_headers = invite_admin(ws, "withdrawal-admin@example.test")
    protected = ws.client.post("/api/presets", headers=ws.mut, json={
        "kind": "upload", "name": "Protected upload default", "default": True,
        "requires_new_password": True, "password": "Protected upload secret 2026",
        "settings": {
            "visibility": "password", "embed": "anywhere", "domains": [],
            "download": False, "upload_metadata": {"license": "cc0"},
        },
    })
    assert protected.status_code == 201, protected.get_data(as_text=True)
    protected = protected.get_json()
    public = ws.client.post("/api/presets", headers=ws.mut, json={
        "kind": "upload", "name": "Public upload option",
        "settings": {
            "visibility": "public", "embed": "anywhere", "domains": [], "download": False,
        },
    })
    assert public.status_code == 201, public.get_data(as_text=True)
    public = public.get_json()

    fallback = admin.get("/api/library/upload-defaults", headers=admin_headers)
    assert fallback.status_code == 200, fallback.get_data(as_text=True)
    fallback = fallback.get_json()
    assert fallback["visibility"] == "password" and fallback["has_password"] is True
    assert fallback["upload_metadata"] == {"license": "cc0"}

    policy = ws.client.get("/api/team/sharing-policy", headers=ws.auth)
    assert policy.status_code == 200, policy.get_data(as_text=True)
    policy = policy.get_json()
    rules = policy["rules"]
    rules["admin"]["modes"] = ["private"]
    rules["contributor"]["modes"] = ["private"]
    changed = ws.client.put("/api/team/sharing-policy", headers=ws.mut, json={
        "revision": policy["revision"], "rules": rules,
    })
    assert changed.status_code == 200, changed.get_data(as_text=True)

    listed = ws.client.get("/api/presets?kind=upload", headers=ws.auth)
    assert listed.status_code == 200, listed.get_data(as_text=True)
    listed = listed.get_json()
    presets = {preset["id"]: preset for preset in listed["presets"]}
    assert set(presets) == {protected["id"], public["id"]}
    assert listed["defaults"]["upload"] == protected["id"]
    for preset in presets.values():
        assert preset["settings"]["visibility"] == "private"
        assert preset["settings"]["embed"] == "disabled"
        assert preset["settings"]["domains"] == []
        assert preset["settings"]["download"] is False
        assert preset["requires_new_password"] is False
    assert presets[protected["id"]]["settings"]["upload_metadata"] == {"license": "cc0"}
    with closing(sqlite3.connect(ws.db)) as db:
        assert db.execute(
            "SELECT count(*) FROM workspace_preset WHERE kind='upload' AND requires_password<>0"
        ).fetchone()[0] == 0
        assert db.execute(
            "SELECT password_hash FROM workspace_preset_default WHERE kind='upload'"
        ).fetchone()[0] is None
        assert db.execute(
            "SELECT password_hash FROM library_upload_defaults WHERE actor='operator'"
        ).fetchone()[0] is None
    for client, headers in ((admin, admin_headers), (ws.client, ws.auth)):
        defaults = client.get("/api/library/upload-defaults", headers=headers)
        assert defaults.status_code == 200, defaults.get_data(as_text=True)
        defaults = defaults.get_json()
        assert defaults["visibility"] == "private"
        assert defaults["has_password"] is False
        assert defaults["upload_metadata"] == {"license": "cc0"}

    uploaded = admin.post("/api/library/uploads", headers=admin_headers, data={
        "file": (io.BytesIO(ws.clip), "Withdrawn upload default.mp4"),
        "upload_id": str(uuid.uuid4()),
    })
    assert uploaded.status_code == 201, uploaded.get_data(as_text=True)
    assert uploaded.get_json()["visibility"] == "private"


def test_unified_presets_list_valued_legacy_visibility_survives_sharing_withdrawal(workspace):
    ws = workspace
    legacy = json.dumps({
        "visibility": ["password"], "embed": "anywhere", "domains": [], "download": False,
        "upload_metadata": {"license": "cc0"},
    })
    with closing(sqlite3.connect(ws.db)) as db, db:
        db.row_factory = sqlite3.Row
        db.execute("INSERT INTO library_upload_defaults VALUES('operator',?,NULL)", (legacy,))
        unified_presets.sync_from_legacy(db, "operator")
        promoted = db.execute(
            """SELECT id,settings FROM workspace_preset
               WHERE kind='upload' AND legacy_key='upload:operator'"""
        ).fetchone()
        assert promoted is not None
        assert json.loads(promoted["settings"]) == {
            "visibility": "private", "embed": "disabled", "domains": [], "download": False,
            "upload_metadata": {"license": "cc0"},
        }
        malformed_id = uuid.uuid4().hex
        db.execute(
            """INSERT INTO workspace_preset(id,kind,name,settings,revision,legacy_key,
               requires_password,created,updated) VALUES(?,?,?,?,?,?,?,?,?)""",
            (malformed_id, "upload", "Malformed upload option",
             json.dumps({"visibility": ["password"], "embed": "disabled", "domains": [], "download": False}),
             "malformed", None, 0, 0.0, 0.0),
        )
        unified_presets.reconcile_withdrawn_upload_modes(db, {"password"})
        unchanged = db.execute(
            "SELECT settings FROM workspace_preset WHERE id=?", (malformed_id,)
        ).fetchone()["settings"]
        assert json.loads(unchanged)["visibility"] == ["password"]

    policy = ws.client.get("/api/team/sharing-policy", headers=ws.auth)
    assert policy.status_code == 200, policy.get_data(as_text=True)
    policy = policy.get_json()
    rules = policy["rules"]
    rules["admin"]["modes"] = ["private"]
    changed = ws.client.put("/api/team/sharing-policy", headers=ws.mut, json={
        "revision": policy["revision"], "rules": rules,
    })
    assert changed.status_code == 200, changed.get_data(as_text=True)

    listed = ws.client.get("/api/presets?kind=upload", headers=ws.auth)
    assert listed.status_code == 200, listed.get_data(as_text=True)
    presets = {preset["id"]: preset for preset in listed.get_json()["presets"]}
    assert presets[promoted["id"]]["settings"]["visibility"] == "private"
    assert presets[malformed_id]["settings"]["visibility"] == ["password"]
    defaults = ws.client.get("/api/library/upload-defaults", headers=ws.auth)
    assert defaults.status_code == 200, defaults.get_data(as_text=True)
    assert defaults.get_json()["visibility"] == "private"


def test_legacy_team_preset_gets_are_read_only_and_writer_tolerant(workspace):
    ws = workspace
    owner, owner_headers, admin, admin_headers = idle_team_sessions(ws)
    with closing(sqlite3.connect(ws.db)) as db, db:
        db.execute(
            "INSERT INTO video_appearance_preset(surface,name,settings) VALUES('watch',?,?)",
            ("Legacy Idle Watch", json.dumps({"theme": "dark", "background": "#224466"})),
        )
    before_sessions = team_session_snapshot(ws)
    before_presets = workspace_preset_snapshot(ws)

    lock = sqlite3.connect(ws.db, timeout=30)
    lock.execute("PRAGMA busy_timeout=30000")
    lock.execute("BEGIN IMMEDIATE")
    results = {}

    def run_gets():
        try:
            results["list"] = owner.get(
                "/api/team/presets", headers=owner_headers
            ).status_code
            results["export"] = owner.get(
                "/api/team/presets/export", headers=owner_headers,
                query_string={
                    "kind": "video_appearance_preset", "surface": "watch",
                    "name": "Legacy Idle Watch",
                },
            ).status_code
            results["appearance"] = owner.get(
                "/api/team/presets/appearance", headers=owner_headers,
                query_string={"surface": "watch", "name": "Legacy Idle Watch"},
            ).status_code
            results["denied"] = admin.get(
                "/api/team/presets/appearance", headers=admin_headers,
                query_string={"surface": "watch", "name": "Legacy Idle Watch"},
            ).status_code
        except BaseException as error:
            results["error"] = repr(error)

    worker = threading.Thread(target=run_gets, daemon=True)
    started = time.monotonic()
    try:
        worker.start()
        worker.join(8)
        finished = not worker.is_alive()
        elapsed = time.monotonic() - started
    finally:
        lock.rollback()
        lock.close()
    worker.join(35)
    assert finished, "Legacy preset GETs must not wait for an active SQLite writer"
    assert elapsed < 8
    assert results == {
        "list": 200, "export": 200, "appearance": 200, "denied": 403,
    }, results
    assert team_session_snapshot(ws) == before_sessions
    assert workspace_preset_snapshot(ws) == before_presets


def test_event_series_whitespace_password_handling(workspace):
    ws = workspace
    draft_response = ws.client.post("/api/event-series", headers=ws.mut, json={})
    assert draft_response.status_code == 201, draft_response.get_data(as_text=True)
    draft = draft_response.get_json()
    body = {
        "revision": draft["revision"],
        "slug": "whitespace-series",
        "settings": draft["settings"] | {
            "title": "Whitespace series", "visibility": "password",
        },
        "view_password": "   ",
    }
    denied = ws.client.put(
        f"/api/event-series/{draft['id']}", headers=ws.mut, json=body
    )
    assert denied.status_code == 422, denied.get_data(as_text=True)
    assert "Enter a password for series viewers." in denied.get_data(as_text=True)
    with closing(sqlite3.connect(ws.db)) as db:
        assert db.execute(
            "SELECT 1 FROM live_series_access WHERE series=?", (draft["id"],)
        ).fetchone() is None

    raw_password = "  series pass  "
    saved = ws.client.put(
        f"/api/event-series/{draft['id']}", headers=ws.mut,
        json=body | {"view_password": raw_password},
    )
    assert saved.status_code == 200, saved.get_data(as_text=True)
    saved = saved.get_json()
    with closing(sqlite3.connect(ws.db)) as db:
        digest = db.execute(
            "SELECT password_hash FROM live_series_access WHERE series=?", (draft["id"],)
        ).fetchone()[0]
    assert check_password_hash(digest, raw_password)
    assert not check_password_hash(digest, "series pass")

    retained = ws.client.put(
        f"/api/event-series/{draft['id']}", headers=ws.mut, json={
            "revision": saved["revision"],
            "slug": "whitespace-series",
            "settings": saved["settings"],
            "view_password": "   ",
        },
    )
    assert retained.status_code == 200, retained.get_data(as_text=True)
    with closing(sqlite3.connect(ws.db)) as db:
        assert db.execute(
            "SELECT password_hash FROM live_series_access WHERE series=?", (draft["id"],)
        ).fetchone()[0] == digest


def test_live_event_whitespace_password_handling(workspace):
    ws = workspace
    now = datetime.now(timezone.utc)
    body = {
        "title": "Whitespace live event",
        "slug": "whitespace-live-event",
        "visibility": "password",
        "type": "live",
        "latency": "standard",
        "save_replay": False,
        "view_password": "   ",
        "schedule": {
            "start": (now + timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M"),
            "end": (now + timedelta(hours=2)).strftime("%Y-%m-%dT%H:%M"),
            "repeat": "none",
            "timezone": "UTC",
            "count": None,
        },
    }
    denied = ws.client.post("/api/live-events", headers=ws.mut, json=body)
    assert denied.status_code == 422, denied.get_data(as_text=True)
    assert "Enter a password for event viewers." in denied.get_data(as_text=True)
    with closing(sqlite3.connect(ws.db)) as db:
        assert db.execute(
            "SELECT 1 FROM live_event WHERE slug=?", ("whitespace-live-event",)
        ).fetchone() is None

    raw_password = "  event pass  "
    created = ws.client.post(
        "/api/live-events", headers=ws.mut,
        json=body | {"view_password": raw_password},
    )
    assert created.status_code == 201, created.get_data(as_text=True)
    event_id = created.get_json()["id"]
    with closing(sqlite3.connect(ws.db)) as db:
        digest = db.execute(
            "SELECT password_hash FROM live_event_access WHERE event=?", (event_id,)
        ).fetchone()[0]
    assert check_password_hash(digest, raw_password)
    assert not check_password_hash(digest, "event pass")

    retained = ws.client.put(
        f"/api/live-events/{event_id}", headers=ws.mut,
        json=body | {"revision": created.get_json()["revision"], "view_password": "   "},
    )
    assert retained.status_code == 200, retained.get_data(as_text=True)
    with closing(sqlite3.connect(ws.db)) as db:
        assert db.execute(
            "SELECT password_hash FROM live_event_access WHERE event=?", (event_id,)
        ).fetchone()[0] == digest


def test_showcase_whitespace_password_handling(workspace):
    ws = workspace
    created = ws.client.post("/api/showcases", headers=ws.mut, json={})
    assert created.status_code == 201, created.get_data(as_text=True)
    created = created.get_json()
    body = {
        "revision": created["revision"],
        "slug": "whitespace-showcase",
        "settings": created["settings"] | {"visibility": "password"},
        "password": "   ",
    }
    denied = ws.client.put(
        f"/api/showcases/{created['id']}", headers=ws.mut, json=body
    )
    assert denied.status_code == 422, denied.get_data(as_text=True)
    assert "Set a password for this showcase." in denied.get_data(as_text=True)
    with closing(sqlite3.connect(ws.db)) as db:
        assert db.execute(
            "SELECT password FROM video_showcase WHERE id=?", (created["id"],)
        ).fetchone()[0] is None

    raw_password = "  showcase pass  "
    saved = ws.client.put(
        f"/api/showcases/{created['id']}", headers=ws.mut,
        json=body | {"password": raw_password},
    )
    assert saved.status_code == 200, saved.get_data(as_text=True)
    saved = saved.get_json()
    with closing(sqlite3.connect(ws.db)) as db:
        digest = db.execute(
            "SELECT password FROM video_showcase WHERE id=?", (created["id"],)
        ).fetchone()[0]
    assert digest and check_password_hash(digest, raw_password)
    assert not check_password_hash(digest, "showcase pass")

    retained = ws.client.put(
        f"/api/showcases/{created['id']}", headers=ws.mut, json={
            "revision": saved["revision"],
            "slug": "whitespace-showcase",
            "settings": saved["settings"],
            "password": "   ",
        },
    )
    assert retained.status_code == 200, retained.get_data(as_text=True)
    with closing(sqlite3.connect(ws.db)) as db:
        assert db.execute(
            "SELECT password FROM video_showcase WHERE id=?", (created["id"],)
        ).fetchone()[0] == digest


def test_sharing_policy_withdrawal_tolerates_corrupt_legacy_privacy_rows(workspace):
    ws = workspace
    deep_json = "[" * 5000 + "]" * 5000
    malformed = "{not-json"
    non_string = json.dumps({
        "visibility": ["password"], "embed": "disabled", "domains": [], "download": False,
    })
    valid = json.dumps({
        "visibility": "password", "embed": "disabled", "domains": [], "download": False,
    })
    valid_upload = json.dumps({
        "visibility": "password", "embed": "anywhere", "domains": ["example.org"], "download": True,
        "upload_metadata": {"license": "cc0"},
    })
    corrupt = (malformed, deep_json, non_string)
    with closing(sqlite3.connect(ws.db)) as db, db:
        db.execute(
            "INSERT INTO library_privacy(work,settings,password_hash,revision,share_key) VALUES(?,?,?,?,NULL)",
            ("valid-policy", valid, "stored-hash", "rev-valid"),
        )
        db.execute(
            "INSERT INTO library_privacy_change(work,settings,password_hash,revision,share_key,approval,listing) VALUES(?,?,?,?,NULL,?,NULL)",
            ("valid-change", valid, "stored-hash", "rev-valid", "approval-valid"),
        )
        db.execute(
            "INSERT INTO library_upload_defaults VALUES(?,?,?)",
            ("valid-upload", valid_upload, "stored-hash"),
        )
        db.execute(
            "INSERT INTO library_folder_privacy(folder,settings,password_hash) VALUES(?,?,?)",
            ("valid-folder", valid, "stored-hash"),
        )
        for index, raw in enumerate(corrupt):
            db.execute(
                "INSERT INTO library_privacy(work,settings,password_hash,revision,share_key) VALUES(?,?,?,?,NULL)",
                (f"bad-policy-{index}", raw, "stored-hash", "rev-bad"),
            )
            db.execute(
                "INSERT INTO library_privacy_change(work,settings,password_hash,revision,share_key,approval,listing) VALUES(?,?,?,?,NULL,?,NULL)",
                (f"bad-change-{index}", raw, "stored-hash", "rev-bad", f"approval-bad-{index}"),
            )
            db.execute(
                "INSERT INTO library_upload_defaults VALUES(?,?,?)",
                (f"bad-upload-{index}", raw, "stored-hash"),
            )
            db.execute(
                "INSERT INTO library_folder_privacy(folder,settings,password_hash) VALUES(?,?,?)",
                (f"bad-folder-{index}", raw, "stored-hash"),
            )

    policy = ws.client.get("/api/team/sharing-policy", headers=ws.auth)
    assert policy.status_code == 200, policy.get_data(as_text=True)
    policy = policy.get_json()
    rules = policy["rules"]
    rules["admin"]["modes"] = ["private"]
    rules["contributor"]["modes"] = ["private"]
    changed = ws.client.put("/api/team/sharing-policy", headers=ws.mut, json={
        "revision": policy["revision"], "rules": rules,
    })
    assert changed.status_code == 200, changed.get_data(as_text=True)

    with closing(sqlite3.connect(ws.db)) as db, db:
        assert json.loads(db.execute(
            "SELECT settings FROM library_privacy WHERE work='valid-policy'"
        ).fetchone()[0]) == {"visibility": "private", "embed": "disabled", "domains": [], "download": False}
        assert db.execute(
            "SELECT password_hash FROM library_privacy WHERE work='valid-policy'"
        ).fetchone()[0] is None
        assert db.execute(
            "SELECT 1 FROM library_privacy_change WHERE work='valid-change'"
        ).fetchone() is None
        valid_defaults = json.loads(db.execute(
            "SELECT settings FROM library_upload_defaults WHERE actor='valid-upload'"
        ).fetchone()[0])
        assert valid_defaults["visibility"] == "private" and valid_defaults["upload_metadata"] == {"license": "cc0"}
        assert db.execute(
            "SELECT password_hash FROM library_upload_defaults WHERE actor='valid-upload'"
        ).fetchone()[0] is None
        assert json.loads(db.execute(
            "SELECT settings FROM library_folder_privacy WHERE folder='valid-folder'"
        ).fetchone()[0])["visibility"] == "private"
        assert db.execute(
            "SELECT password_hash FROM library_folder_privacy WHERE folder='valid-folder'"
        ).fetchone()[0] is None
        for table, key, prefix in (
            ("library_privacy", "work", "bad-policy-"),
            ("library_privacy_change", "work", "bad-change-"),
            ("library_upload_defaults", "actor", "bad-upload-"),
            ("library_folder_privacy", "folder", "bad-folder-"),
        ):
            assert db.execute(
                f"SELECT COUNT(*) FROM {table} WHERE {key} LIKE ? AND settings IN (?,?,?)",
                (prefix + "%", *corrupt),
            ).fetchone()[0] == 3


def test_upload_multipart_deep_overrides_and_corrupt_folder_fallback(workspace):
    ws = workspace
    deep_json = "[" * 5000 + "]" * 5000
    defaults = ws.client.put("/api/library/upload-defaults", headers=ws.mut, json={
        "visibility": "unlisted", "embed": "anywhere", "domains": [], "download": False,
    })
    assert defaults.status_code == 200, defaults.get_data(as_text=True)

    for field, value in (("privacy", deep_json), ("privacy", "[]"), ("upload_metadata", deep_json)):
        response = ws.client.post("/api/library/uploads", headers=ws.mut, data={
            "file": (io.BytesIO(ws.clip), f"Deep {field}.mp4"),
            "upload_id": str(uuid.uuid4()),
            field: value,
        })
        assert response.status_code == 400, response.get_data(as_text=True)

    folder = create_folder(ws, "Corrupt folder rule")
    non_string = json.dumps({
        "visibility": ["unlisted"], "embed": "disabled", "domains": [], "download": False,
    })
    first = None
    for index, raw in enumerate((deep_json, "{not-json", non_string)):
        with closing(sqlite3.connect(ws.db)) as db, db:
            db.execute(
                """INSERT INTO library_folder_privacy(folder,settings,password_hash) VALUES(?,?,?)
                   ON CONFLICT(folder) DO UPDATE SET settings=excluded.settings,password_hash=excluded.password_hash""",
                (folder, raw, "stored-hash"),
            )
        upload_id = str(uuid.uuid4())
        uploaded = ws.client.post("/api/library/uploads", headers=ws.mut, data={
            "file": (io.BytesIO(ws.clip), f"Corrupt folder {index}.mp4"),
            "upload_id": upload_id,
            "folder": folder,
        })
        assert uploaded.status_code == 201, uploaded.get_data(as_text=True)
        receipt = uploaded.get_json()
        assert receipt["visibility"] == "unlisted"
        if first is None:
            first = (receipt["id"], upload_id)

    uid, upload_id = first
    with closing(sqlite3.connect(ws.db)) as db, db:
        db.execute("UPDATE library_privacy SET settings=? WHERE work=?", (deep_json, uid))
    repeated = ws.client.post("/api/library/uploads", headers=ws.mut, data={
        "file": (io.BytesIO(ws.clip), "Corrupt folder 0.mp4"),
        "upload_id": upload_id,
    })
    assert repeated.status_code == 200, repeated.get_data(as_text=True)
    assert repeated.get_json()["visibility"] == "private"


def test_corrupt_legacy_privacy_rows_fail_closed_for_library_privacy_group_and_watch_reads(workspace):
    ws = workspace
    deep_json = "[" * 5000 + "]" * 5000
    malformed = "{not-json"
    non_string = json.dumps({
        "visibility": ["public"], "embed": "anywhere", "domains": [], "download": False,
    })
    public = upload_video(ws, "Valid public privacy read")
    works = [upload_video(ws, f"Corrupt privacy read {index}") for index in range(3)]
    with closing(sqlite3.connect(ws.db)) as db, db:
        for uid, raw in zip(works, (deep_json, malformed, non_string)):
            db.execute("UPDATE library_privacy SET settings=? WHERE work=?", (raw, uid))
        db.execute("INSERT INTO library_embed_pages VALUES(?,?)", (works[0], deep_json))

    listed = ws.client.get("/api/library", headers=ws.auth)
    assert listed.status_code == 200, listed.get_data(as_text=True)
    visible = {item["id"]: item for item in listed.get_json()}
    assert visible[public]["visibility"] == "public"
    for uid in works:
        assert visible[uid]["visibility"] == "private"

    for uid in works:
        privacy = ws.client.get(f"/api/library/work/{uid}/privacy", headers=ws.auth)
        assert privacy.status_code == 200, privacy.get_data(as_text=True)
        privacy = privacy.get_json()
        assert privacy["visibility"] == "private"
        assert privacy["watch"] is None and privacy["embed_url"] is None

    group = ws.client.get(f"/api/library/work/{works[0]}/group-playback", headers=ws.auth)
    assert group.status_code == 200, group.get_data(as_text=True)
    assert group.get_json()["can_grant"] is False

    for uid in works:
        watch = ws.client.get(f"/watch/work/{uid}")
        assert watch.status_code == 404, watch.get_data(as_text=True)

    valid_watch = ws.client.get(f"/watch/work/{public}")
    assert valid_watch.status_code == 200, valid_watch.get_data(as_text=True)
    links = ws.client.get(f"/api/library/work/{works[0]}/file-links", headers=ws.auth)
    assert links.status_code == 200, links.get_data(as_text=True)
    assert links.get_json()["state"] == "unavailable"
    storage = ws.client.get("/api/library/storage", headers=ws.auth)
    assert storage.status_code == 200, storage.get_data(as_text=True)

    mapping = ws.client.get("/api/embed-map.csv", headers=ws.auth)
    assert mapping.status_code == 200, mapping.get_data(as_text=True)
    text = mapping.get_data(as_text=True)
    assert f"/watch/work/{works[0]}" not in text
    assert f"/embed/work/{works[0]}" not in text

    manifest = json.loads((ws.root / "manifest.json").read_text(encoding="utf-8"))
    works_by_id = {item["id"]: item for item in manifest["works"]}
    with closing(sqlite3.connect(ws.db)) as db:
        db.row_factory = sqlite3.Row
        corrupt_work = works_by_id[works[0]]
        assert event_program.permitted(db, corrupt_work, "public") is False
        assert library_file_links.active_policy(db, corrupt_work, vimeo_privacy.permits) == (None, None)
        assert library_showcases.content_policy(
            db, corrupt_work, vimeo_privacy.permits, library_showcases.DEFAULTS,
            False, "", False,
        ) is None
        public_videos = library_interactivity.public_videos(
            db, lambda: list(works_by_id.values()), lambda con, item: item["title"],
            vimeo_privacy.permits, works[0],
        )
        assert public in {item["id"] for item in public_videos}
        assert not ({*works} & {item["id"] for item in public_videos})
        db.execute("INSERT INTO team_owned_work(work,member) VALUES(?,?)", (works[0], "preview-member"))
        preview = creator_private_mode.preview(db, "preview-member")
        assert preview["owned"] == 1 and preview["public"] == 0
        revision = db.execute(
            "SELECT revision FROM library_privacy WHERE work=?", (works[0],)
        ).fetchone()["revision"]
        db.execute(
            "INSERT INTO audience_group VALUES(?,?,?,?,?,?,?,?)",
            ("group-1", "group-one", "owner-1", "Group one", "", "public", "group-rev", 0.0),
        )
        db.execute(
            "INSERT INTO action(id,step,payload,status,decision,actor,created) VALUES(?,?,?,?,?,?,?)",
            ("group-grant-action", "publication", "{}", "eligible", "automatic", None, 0.0),
        )
        db.execute(
            "INSERT INTO audience_group_playback_grant VALUES(?,?,?,?,?)",
            ("group-1", works[0], revision, "grant-rev", "group-grant-action"),
        )
        db.commit()
        assert group_protected.available(db, "group-1") == []


def test_corrupt_legacy_regional_policy_and_export_stay_safe(workspace):
    ws = workspace
    work = upload_video(ws, "Corrupt regional policy work")
    deep_json = "[" * 5000 + "]" * 5000
    variants = (
        deep_json,
        "{not-json",
        json.dumps({"mode": ["allow"], "areas": ["US-CO"]}),
    )
    for raw in variants:
        with closing(sqlite3.connect(ws.db)) as db, db:
            db.execute("INSERT OR REPLACE INTO library_regional_availability(work,policy) VALUES(?,?)", (work, raw))
        regions = ws.client.get(f"/api/library/work/{work}/regions", headers=ws.auth)
        assert regions.status_code == 409, regions.get_data(as_text=True)
        exported = ws.client.get(f"/api/library/work/{work}/regions/export", headers=ws.auth)
        assert exported.status_code == 409, exported.get_data(as_text=True)

    with closing(sqlite3.connect(ws.db)) as db, db:
        db.execute("INSERT OR REPLACE INTO library_regional_availability(work,policy) VALUES(?,?)", (work, deep_json))
    watch = ws.client.get(f"/watch/work/{work}")
    assert watch.status_code == 404, watch.get_data(as_text=True)

    with closing(sqlite3.connect(ws.db)) as db, db:
        db.execute("DELETE FROM library_regional_availability WHERE work=?", (work,))
        db.execute("UPDATE library_privacy SET settings=? WHERE work=?", (deep_json, work))
        db.execute(
            """INSERT OR REPLACE INTO library_protected_media(work,state,source,active_source)
               VALUES(?,?,?,NULL)""",
            (work, "ready", work),
        )
    target = ws.tmp / "corrupt-privacy-export"
    export(ws.root, ws.db, target)
    rights = json.loads((target / "rights-and-routes.json").read_text(encoding="utf-8"))
    record, = [item for item in rights["library_protected_media"] if item["work"] == work]
    assert record["privacy"] is None
    manifest = json.loads((target / "collection" / "manifest.json").read_text(encoding="utf-8"))
    assert next(item for item in manifest["works"] if item["id"] == work)["publication"] == "private"

    with closing(sqlite3.connect(ws.db)) as db, db:
        db.execute("INSERT OR REPLACE INTO library_regional_availability(work,policy) VALUES(?,?)", (work, deep_json))
    failed = ws.tmp / "deep-regional-export"
    with pytest.raises(ValueError):
        export(ws.root, ws.db, failed)
    assert not failed.exists()


def test_corrupt_legacy_privacy_blocks_review_link_recommendations(workspace):
    ws = workspace
    reviewed = upload_video(ws, "Review link host")
    eligible = upload_video(ws, "Eligible recommendation")
    corrupt = upload_video(ws, "Corrupt recommendation")
    deep_json = "[" * 5000 + "]" * 5000
    with closing(sqlite3.connect(ws.db)) as db, db:
        db.execute("UPDATE library_privacy SET settings=? WHERE work=?", (deep_json, corrupt))
        for uid, title in ((eligible, "Eligible recommendation"), (corrupt, "Corrupt recommendation")):
            db.execute(
                """INSERT OR REPLACE INTO route
                   (kind,slug,destination,description,public_record,current_action)
                   VALUES('work',?,?,?,?,NULL)""",
                (uid, "/watch/work/" + uid, title, 0),
            )

    created = ws.client.post(
        f"/api/library/work/{reviewed}/review-links", headers=ws.mut,
        json={
            "name": "Corrupt recommendation", "password": "review-passphrase",
            "allow_comment": True, "show_other_videos": True,
        },
    )
    assert created.status_code == 201, created.get_data(as_text=True)
    link = created.get_json()
    anonymous = ws.app.test_client()
    locked = anonymous.get(link["path"])
    assert locked.status_code == 200, locked.get_data(as_text=True)
    unlocked = anonymous.post(link["path"] + "/unlock", data={"password": "review-passphrase"})
    assert unlocked.status_code == 303, unlocked.get_data(as_text=True)
    page = anonymous.get(unlocked.headers["Location"])
    assert page.status_code == 200, page.get_data(as_text=True)
    html = page.get_data(as_text=True)
    assert f'href="/watch/work/{eligible}"' in html
    assert f'href="/watch/work/{corrupt}"' not in html


def test_corrupt_legacy_discovery_and_sitemap_reads_stay_available(tmp_path, monkeypatch):
    monkeypatch.setenv("CUEPORCH_PUBLIC_URL", "https://station.example")
    monkeypatch.setattr(institution.library_worker, "start", lambda *args, **kwargs: lambda: None)
    root = tmp_path / "collection"
    (root / "objects").mkdir(parents=True)
    (root / "manifest.json").write_text(
        json.dumps(dict(institution="Station", schema=1, works=[])), encoding="utf-8",
    )
    clip = tmp_path / "clip.mp4"
    fixture(clip)
    operator = secrets.token_urlsafe(32)
    database = tmp_path / "workspace.sqlite"
    deep_json = "[" * 5000 + "]" * 5000
    with ExitStack() as cleanup:
        app = institution.create_app(root, database, operator, "Station")
        for name, stop in app.extensions.items():
            if name.startswith("stop_") and callable(stop):
                cleanup.callback(stop)
        client = app.test_client()
        auth = {"Authorization": "Bearer " + operator}
        ws = SimpleNamespace(
            app=app, client=client, auth=auth, mut=auth | LOGIN_HEADERS,
            root=root, db=database, tmp=tmp_path, clip=clip.read_bytes(),
        )
        public_work = upload_video(ws, "Discovery public work")
        corrupt_work = upload_video(ws, "Discovery corrupt work")
        nonstring_work = upload_video(ws, "Discovery non-string work")
        with closing(sqlite3.connect(database)) as db, db:
            db.execute("UPDATE library_privacy SET settings=? WHERE work=?", (deep_json, corrupt_work))
            db.execute(
                "UPDATE library_privacy SET settings=? WHERE work=?",
                (json.dumps({
                    "visibility": ["public"], "embed": "anywhere", "domains": [], "download": False,
                }), nonstring_work),
            )
            db.execute(
                "INSERT INTO action VALUES(?,?,?,?,?,?,?)",
                ("deep-series-action", "publication", "{}", "eligible", "automatic", None, 0.0),
            )
            db.execute(
                "INSERT INTO live_series_page VALUES(?,?,?,?,?,?)",
                ("deep-series", "deep-series", "deep-rev", deep_json, "deep-series-action",
                 "2026-01-01T00:00:00Z"),
            )
            db.execute(
                "INSERT INTO video_showcase VALUES(?,?,?,?,NULL,?)",
                ("corrupt-showcase", "corrupt-showcase", "corrupt-showcase-rev", deep_json,
                 "2026-01-01T00:00:00Z"),
            )

        listing = client.get("/")
        assert listing.status_code == 200, listing.get_data(as_text=True)
        html = listing.get_data(as_text=True)
        assert f"/watch/work/{public_work}" in html
        assert corrupt_work not in html
        assert nonstring_work not in html

        sitemap = client.get("/sitemap.xml")
        assert sitemap.status_code == 200, sitemap.get_data(as_text=True)
        xml = sitemap.get_data(as_text=True)
        assert f"/watch/work/{public_work}" in xml
        assert corrupt_work not in xml and nonstring_work not in xml
        assert "deep-series" not in xml
        assert "corrupt-showcase" not in xml


def test_corrupt_legacy_privacy_survives_vimeo_source_privacy_reads(workspace):
    ws = workspace
    manifest_path = ws.root / "manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    digest = hashlib.sha256(ws.clip).hexdigest()
    (ws.root / "objects" / digest).write_bytes(ws.clip)
    work = {
        "id": "vimeo-corrupt-privacy-read",
        "title": "Vimeo corrupt privacy read",
        "provider": "vimeo",
        "asset_type": "video",
        "source_id": "123",
        "source_url": "https://vimeo.com/123",
        "source_privacy": "public",
        "source_embed_policy": "public",
        "source_privacy_details": {"download": False},
        "disposition": "playable",
        "files": [{"role": "playback", "format": "mp4", "sha256": digest, "bytes": len(ws.clip)}],
    }
    manifest["works"].append(work)
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
    deep_json = "[" * 5000 + "]" * 5000
    with closing(sqlite3.connect(ws.db)) as db, db:
        db.row_factory = sqlite3.Row
        db.execute(
            "INSERT INTO library_privacy(work,settings,password_hash,revision,share_key) VALUES(?,?,?,?,NULL)",
            (work["id"], deep_json, None, "corrupt-rev"),
        )
        db.execute(
            "INSERT INTO action VALUES(?,?,?,?,?,?,?)",
            ("library-share-corrupt-rev", "publication", deep_json, "eligible", "automatic", None, 0.0),
        )
        assert vimeo_privacy.catalog_state(db, work)["state"] == "local"
        assert vimeo_privacy.catalog_restore_revision(db, work["id"]) is None

    endpoint = f"/api/library/work/{work['id']}/source-privacy"
    current = ws.client.get(endpoint, headers=ws.auth)
    assert current.status_code == 200, current.get_data(as_text=True)
    current = current.get_json()
    assert current["settings"]["visibility"] == "public"
    assert current["paths"] is None

    restored = ws.client.put(endpoint, headers=ws.mut, json={"password": ""})
    assert restored.status_code == 200, restored.get_data(as_text=True)
    restored = restored.get_json()
    assert restored["settings"]["visibility"] == "public"
    assert restored["paths"]["watch"] == f"/watch/work/{work['id']}"


def test_institution_export_rejects_corrupt_legacy_rows_for_every_column(workspace):
    ws = workspace
    work = upload_video(ws, "Legacy export table work")
    deep_json = "[" * 5000 + "]" * 5000
    malformed = "{not-json"
    with closing(sqlite3.connect(ws.db)) as db, db:
        db.execute(
            "INSERT OR REPLACE INTO video_editor_project VALUES(?,?,?,?,?,?)",
            (work, "operator", "export-editor-rev", "base", "{}", "2026-01-01T00:00:00Z"),
        )
        db.execute("INSERT OR REPLACE INTO library_embed_pages VALUES(?,?)", (work, "[]"))
        db.execute("INSERT OR REPLACE INTO library_video_details VALUES(?,?)", (work, "{}"))
        db.execute(
            "INSERT OR REPLACE INTO creator_profile VALUES(?,?,?,?,?,?,?,?,?)",
            ("export-profile-member", "export-profile", "Export profile", "Bio", "[]", 0, None, "[]", "export-profile-rev"),
        )
        db.execute(
            "INSERT OR REPLACE INTO creator_profile_display VALUES(?,?,?,?,?)",
            ("export-profile-member", "", 0, None, "{}"),
        )
        db.execute(
            "INSERT OR REPLACE INTO video_file_link VALUES(?,?,?,?,?,?,?,?)",
            ("export-file-link", work, "export-version", "public", "direct", "ready", "[]", None),
        )
        db.execute(
            "INSERT OR REPLACE INTO video_showcase VALUES(?,?,?,?,NULL,?)",
            ("export-showcase", "export-showcase", "export-showcase-rev", "{}", "2026-01-01T00:00:00Z"),
        )
        db.execute(
            "INSERT OR REPLACE INTO team_brand_kit_revision VALUES(?,?,?)",
            ("export-brand-rev", "export-kit", json.dumps({"style": {}})),
        )
        db.execute(
            "INSERT OR REPLACE INTO video_presentation VALUES(?,?,?)",
            (work, "export-version", json.dumps({"cards": [], "ending": {"mode": "default"}})),
        )
        db.execute(
            "INSERT OR REPLACE INTO live_scene_deck VALUES(?,?,?)",
            ("export-event", "export-scene-rev", "{}"),
        )

    baseline = ws.tmp / "legacy-export-valid"
    export(ws.root, ws.db, baseline)
    rights = json.loads((baseline / "rights-and-routes.json").read_text(encoding="utf-8"))
    assert rights["library_embed_pages"] == [{"work": work, "pages": []}]
    assert rights["video_showcase"][0]["settings"] == {}
    assert "live_scene_decks" not in rights

    targets = (
        ("video_editor_project", "contents", "work", work, "{}", (malformed, "[]")),
        ("library_embed_pages", "pages", "work", work, "[]", (malformed, deep_json, "[1]")),
        ("library_video_details", "metadata", "work", work, "{}", (malformed, "[]")),
        ("creator_profile", "links", "member", "export-profile-member", "[]", (malformed, "[1]")),
        ("creator_profile", "featured", "member", "export-profile-member", "[]", (malformed, "{}")),
        ("creator_profile_display", "work_metadata", "member", "export-profile-member", "{}", (malformed, "[]")),
        ("video_file_link", "renditions", "id", "export-file-link", "[]", (malformed, "{}")),
        ("video_showcase", "settings", "id", "export-showcase", "{}", (malformed, deep_json, "[]")),
        ("team_brand_kit_revision", "settings", "revision", "export-brand-rev",
         json.dumps({"style": {}}), (malformed, json.dumps({"style": []}))),
        ("video_presentation", "settings", "work", work,
         json.dumps({"cards": [], "ending": {"mode": "default"}}),
         (malformed, json.dumps({"cards": [], "ending": []}))),
        ("live_scene_deck", "settings", "event", "export-event", "{}", (malformed, "[]")),
    )
    for table, column, key_column, key, valid, variants in targets:
        for index, raw in enumerate(variants):
            with closing(sqlite3.connect(ws.db)) as db, db:
                db.execute(f"UPDATE {table} SET {column}=? WHERE {key_column}=?", (raw, key))
            target = ws.tmp / f"legacy-export-{table}-{column}-{index}"
            with pytest.raises(ValueError):
                export(ws.root, ws.db, target)
            assert not target.exists()
        with closing(sqlite3.connect(ws.db)) as db, db:
            db.execute(f"UPDATE {table} SET {column}=? WHERE {key_column}=?", (valid, key))


def test_event_series_api_public_and_host_reads_tolerate_corrupt_legacy_rows(workspace):
    ws = workspace
    deep_json = "[" * 5000 + "]" * 5000
    malformed = "{not-json"
    now = datetime.now(timezone.utc) + timedelta(days=2)

    def create_event(slug, title):
        response = ws.client.post("/api/live-events", headers=ws.mut, json={
            "title": title,
            "schedule": {
                "start": now.strftime("%Y-%m-%dT%H:%M"),
                "end": (now + timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M"),
                "repeat": "none", "timezone": "UTC",
            },
            "visibility": "public", "type": "live", "latency": "standard",
            "save_replay": True, "slug": slug,
        })
        assert response.status_code == 201, response.get_data(as_text=True)
        return response.get_json()["id"]

    valid_event = create_event("series-valid-event", "Series valid event")
    corrupt_event = create_event("series-corrupt-event", "Series corrupt event")
    draft_response = ws.client.post("/api/event-series", headers=ws.mut, json={})
    assert draft_response.status_code == 201, draft_response.get_data(as_text=True)
    draft = draft_response.get_json()
    settings = draft["settings"] | {
        "title": "Legacy series", "visibility": "public", "events": [valid_event, corrupt_event],
    }
    saved = ws.client.put(f"/api/event-series/{draft['id']}", headers=ws.mut, json={
        "revision": draft["revision"], "slug": "legacy-series", "settings": settings,
    })
    assert saved.status_code == 200, saved.get_data(as_text=True)
    saved = saved.get_json()
    series_id = draft["id"]
    with closing(sqlite3.connect(ws.db)) as db, db:
        original_series = db.execute(
            "SELECT settings FROM live_series_page WHERE id=?", (series_id,)
        ).fetchone()[0]
        original_event = db.execute(
            "SELECT settings FROM live_event WHERE id=?", (corrupt_event,)
        ).fetchone()[0]
        db.execute(
            "INSERT OR REPLACE INTO live_occurrence VALUES(?,?,?,?,?)",
            (corrupt_event, 1700000000, "", "", "replay"),
        )

    for raw in (deep_json, malformed, "[]"):
        with closing(sqlite3.connect(ws.db)) as db, db:
            db.execute("UPDATE live_series_page SET settings=? WHERE id=?", (raw, series_id))
        listing = ws.client.get("/api/event-series", headers=ws.auth)
        assert listing.status_code == 200, listing.get_data(as_text=True)
        entry = next(item for item in listing.get_json()["series"] if item["id"] == series_id)
        assert entry["settings"]["visibility"] == "private"
        assert entry["settings"]["events"] == []
        public = ws.client.get("/event-series/legacy-series")
        assert public.status_code == 404, public.get_data(as_text=True)

    with closing(sqlite3.connect(ws.db)) as db, db:
        db.execute("UPDATE live_series_page SET settings=? WHERE id=?", (deep_json, series_id))
    repaired = ws.client.put(f"/api/event-series/{series_id}", headers=ws.mut, json={
        "revision": saved["revision"], "slug": "legacy-series", "settings": settings,
    })
    assert repaired.status_code == 200, repaired.get_data(as_text=True)

    for raw in (
        deep_json,
        malformed,
        "[]",
        json.dumps({"visibility": ["public"]}),
        json.dumps({"visibility": "public", "schedule": None, "embed_policy": None, "setup": None}),
    ):
        with closing(sqlite3.connect(ws.db)) as db, db:
            db.execute("UPDATE live_event SET settings=? WHERE id=?", (raw, corrupt_event))
        listing = ws.client.get("/api/event-series", headers=ws.auth)
        assert listing.status_code == 200, listing.get_data(as_text=True)
        payload = listing.get_json()
        event_ids = {item["id"] for item in payload["events"]}
        assert valid_event in event_ids and corrupt_event not in event_ids
        assert payload["recordings"] == []
        public = ws.client.get("/event-series/legacy-series")
        assert public.status_code == 200, public.get_data(as_text=True)
        html = public.get_data(as_text=True)
        assert "Series valid event" in html and "Series corrupt event" not in html

    with closing(sqlite3.connect(ws.db)) as db, db:
        db.execute("UPDATE live_event SET settings=? WHERE id=?", (original_event, corrupt_event))
        db.execute(
            "INSERT OR REPLACE INTO live_series_page VALUES(?,?,?,?,NULL,?)",
            ("alias-valid", "alias-valid", "alias-valid-rev",
             json.dumps({"title": "Alias", "visibility": "public", "custom_host": "alias.example.test", "events": []}),
             "2026-01-01T00:00:00Z"),
        )
        db.execute(
            "INSERT OR REPLACE INTO live_series_page VALUES(?,?,?,?,NULL,?)",
            ("alias-deep", "alias-deep", "alias-deep-rev", deep_json, "2026-01-01T00:00:00Z"),
        )
        db.execute(
            "INSERT OR REPLACE INTO live_series_page VALUES(?,?,?,?,NULL,?)",
            ("alias-malformed", "alias-malformed", "alias-malformed-rev", malformed, "2026-01-01T00:00:00Z"),
        )
        db.execute(
            "INSERT OR REPLACE INTO live_series_page VALUES(?,?,?,?,NULL,?)",
            ("alias-shape", "alias-shape", "alias-shape-rev",
             json.dumps({"custom_host": ["not-a-string"]}), "2026-01-01T00:00:00Z"),
        )
    with closing(sqlite3.connect(ws.db)) as db:
        db.row_factory = sqlite3.Row
        assert event_series_pages.read_alias(db, "alias.example.test")["id"] == "alias-valid"
        with pytest.raises(HTTPException) as missing:
            event_series_pages.read_alias(db, "missing.example.test")
        assert missing.value.code == 404
        with pytest.raises(HTTPException) as duplicate:
            event_series_pages.require_unique_host(db, "new-series", "alias.example.test")
        assert duplicate.value.code == 409
        event_series_pages.require_unique_host(db, "new-series", "free.example.test")


def test_migration_and_showcase_import_tolerate_corrupt_legacy_settings(tmp_path, monkeypatch):
    monkeypatch.setattr(institution.library_worker, "start", lambda *args, **kwargs: lambda: None)
    root = tmp_path / "collection"
    (root / "objects").mkdir(parents=True)
    (root / "manifest.json").write_text(
        json.dumps(dict(institution="Station", schema=1, works=[])), encoding="utf-8",
    )
    database = tmp_path / "workspace.sqlite"
    deep_json = "[" * 5000 + "]" * 5000
    malformed = "{not-json"
    progress = tmp_path / "workspace-vimeo-progress.json"
    progress.write_text(json.dumps({"state": "transferred", "action": "transfer-1"}), encoding="utf-8")
    migration = tmp_path / "workspace-vimeo"
    migration.mkdir()
    snapshot = migration / "manifest.json"
    source = "vimeo:showcase:1"
    snapshot.write_text(json.dumps({
        "works": [],
        "showcases": [{
            "uri": source, "title": "Legacy showcase", "description": "",
            "members": ["work-a"], "membership_complete": True,
        }],
        "channels": [],
    }), encoding="utf-8")
    operator = secrets.token_urlsafe(32)
    with ExitStack() as cleanup:
        app = institution.create_app(root, database, operator, "Station")
        for name, stop in app.extensions.items():
            if name.startswith("stop_") and callable(stop):
                cleanup.callback(stop)
        client = app.test_client()
        auth = {"Authorization": "Bearer " + operator}
        with closing(sqlite3.connect(database)) as db, db:
            db.execute(
                "INSERT INTO video_showcase VALUES(?,?,?,?,NULL,?)",
                ("showcase-a", "showcase-a", "showcase-rev", "{}", "2026-01-01T00:00:00Z"),
            )
            db.execute(
                "INSERT INTO video_showcase_migration VALUES(?,?,?)",
                (source, "showcase-a", json.dumps({})),
            )
        for raw in (
            deep_json,
            malformed,
            "[]",
            json.dumps({"videos": "not-a-list"}),
            json.dumps({"videos": [{"bad": 1}]}),
        ):
            with closing(sqlite3.connect(database)) as db, db:
                db.execute("UPDATE video_showcase SET settings=? WHERE id='showcase-a'", (raw,))
            response = client.get("/api/migration", headers=auth)
            assert response.status_code == 200, response.get_data(as_text=True)
            payload = response.get_json()
            assert payload["state"] == "transferred"
            showcase = payload["showcases"][0]
            assert showcase["target"] == "showcase-a"
            assert showcase["destination_member_count"] == 0

        snapshot.write_text(deep_json, encoding="utf-8")
        failed = client.get("/api/migration", headers=auth)
        assert failed.status_code == 200, failed.get_data(as_text=True)
        assert failed.get_json()["state"] == "failed"

        snapshot.write_text(json.dumps({"works": [], "showcases": [{
            "uri": source, "title": "Legacy showcase", "description": "",
            "members": ["work-a"], "membership_complete": True,
        }]}), encoding="utf-8")
        with closing(sqlite3.connect(database)) as db, db:
            db.row_factory = sqlite3.Row
            db.execute("UPDATE video_showcase SET settings=? WHERE id='showcase-a'", (deep_json,))
            db.execute(
                "UPDATE video_showcase_migration SET inventory=? WHERE source=?",
                (deep_json, source),
            )
            record = {
                "id": "showcase-a", "uri": source, "title": "Legacy showcase",
                "description": "", "members": ["work-b"], "membership_complete": True,
            }
            library_showcases.import_showcases(db, [record], tmp_path)
            db.execute(
                "UPDATE video_showcase_migration SET inventory=? WHERE source=?",
                (json.dumps({"pending_members_revision": "showcase-rev"}), source),
            )
            library_showcases.import_showcases(db, [record], tmp_path)
            assert db.execute(
                "SELECT settings FROM video_showcase WHERE id='showcase-a'"
            ).fetchone()["settings"] == deep_json


def test_presentation_reads_and_public_watch_tolerate_corrupt_legacy_settings(workspace):
    ws = workspace
    work = upload_video(ws, "Corrupt presentation read work")
    current = ws.client.get(f"/api/library/work/{work}/presentation", headers=ws.auth)
    assert current.status_code == 200, current.get_data(as_text=True)
    version = current.get_json()["version"]
    deep_json = "[" * 5000 + "]" * 5000
    malformed = "{not-json"
    for raw in (
        deep_json,
        malformed,
        "[]",
        json.dumps({"cards": [{"start": "bad"}], "ending": {"mode": "more"}}),
        json.dumps({"cards": "not-a-list", "ending": {"mode": "default"}}),
    ):
        with closing(sqlite3.connect(ws.db)) as db, db:
            db.execute(
                "INSERT OR REPLACE INTO video_presentation VALUES(?,?,?)", (work, version, raw)
            )
        presentation = ws.client.get(f"/api/library/work/{work}/presentation", headers=ws.auth)
        assert presentation.status_code == 200, presentation.get_data(as_text=True)
        assert presentation.get_json()["settings"] == {"cards": [], "ending": {"mode": "default"}}
        watch = ws.client.get(f"/watch/work/{work}")
        assert watch.status_code == 200, watch.get_data(as_text=True)


def test_live_event_program_and_worker_reads_tolerate_corrupt_legacy_settings(workspace):
    ws = workspace
    deep_json = "[" * 5000 + "]" * 5000
    malformed = "{not-json"
    now = datetime.now(timezone.utc) + timedelta(days=2)

    def create_event(slug, title):
        response = ws.client.post("/api/live-events", headers=ws.mut, json={
            "title": title,
            "schedule": {
                "start": now.strftime("%Y-%m-%dT%H:%M"),
                "end": (now + timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M"),
                "repeat": "none", "timezone": "UTC",
            },
            "visibility": "public", "type": "live", "latency": "standard",
            "save_replay": True, "slug": slug,
        })
        assert response.status_code == 201, response.get_data(as_text=True)
        return response.get_json()

    valid = create_event("program-valid-event", "Program valid event")
    corrupt = create_event("program-corrupt-event", "Program corrupt event")
    valid_id, corrupt_id = valid["id"], corrupt["id"]
    opens = corrupt["occurrences"][0]["id"]
    with closing(sqlite3.connect(ws.db)) as db, db:
        original_settings = db.execute(
            "SELECT settings FROM live_event WHERE id=?", (corrupt_id,)
        ).fetchone()[0]
        db.execute(
            "INSERT OR REPLACE INTO live_occurrence VALUES(?,?,?,?,?)",
            (corrupt_id, 1700000000, "", "remote-marker", "ready"),
        )

    for index, raw in enumerate((deep_json, malformed, "{}", json.dumps([{"work": []}]))):
        revision = uuid.uuid4().hex
        with closing(sqlite3.connect(ws.db)) as db, db:
            db.execute(
                "INSERT OR REPLACE INTO live_program VALUES(?,?,?,?,?,?)",
                (corrupt_id, opens, revision, raw, "scheduled", None),
            )
        program = ws.client.get(f"/api/live-events/{corrupt_id}/{opens}/program", headers=ws.auth)
        assert program.status_code == 200, program.get_data(as_text=True)
        assert program.get_json()["sources"] == []

    @contextmanager
    def tx():
        with closing(sqlite3.connect(ws.db)) as con, con:
            con.row_factory = sqlite3.Row
            con.execute("BEGIN IMMEDIATE")
            yield con

    (ws.tmp / "interpreted-replays").mkdir(exist_ok=True)
    for raw in (
        deep_json,
        malformed,
        "[]",
        json.dumps({"visibility": ["public"]}),
        json.dumps({"visibility": "public", "schedule": None, "embed_policy": None, "setup": None}),
    ):
        with closing(sqlite3.connect(ws.db)) as db, db:
            db.execute("UPDATE live_event SET settings=? WHERE id=?", (raw, corrupt_id))
        listed = ws.client.get("/api/live-events", headers=ws.auth)
        assert listed.status_code == 200, listed.get_data(as_text=True)
        ids = {item["id"] for item in listed.get_json()["events"]}
        assert valid_id in ids and corrupt_id not in ids
        detail = ws.client.get(f"/api/live-events/{corrupt_id}", headers=ws.auth)
        assert detail.status_code == 404, detail.get_data(as_text=True)
        program = ws.client.get(f"/api/live-events/{corrupt_id}/{opens}/program", headers=ws.auth)
        assert program.status_code == 404, program.get_data(as_text=True)
        library_events.publish_replays(tx, ws.db, None, None, None)

    with closing(sqlite3.connect(ws.db)) as db, db:
        db.execute("UPDATE live_event SET settings=? WHERE id=?", (original_settings, corrupt_id))

    programs = event_program.Programs(ws.app, tx, ws.root, ws.db, lambda: [], SimpleNamespace())
    revision = uuid.uuid4().hex
    with closing(sqlite3.connect(ws.db)) as db, db:
        db.execute(
            "INSERT OR REPLACE INTO live_program VALUES(?,?,?,?,?,?)",
            (corrupt_id, opens, revision, deep_json, "queued", None),
        )
    programs.prepare_one()
    with closing(sqlite3.connect(ws.db)) as db:
        state, error = db.execute(
            "SELECT state,error FROM live_program WHERE event=? AND opens=?", (corrupt_id, opens)
        ).fetchone()
    assert state == "failed" and "sources are unavailable" in error

    with closing(sqlite3.connect(ws.db)) as db, db:
        db.execute("UPDATE live_event SET settings=? WHERE id=?", (malformed, corrupt_id))
        db.execute(
            "INSERT OR REPLACE INTO live_program VALUES(?,?,?,?,?,?)",
            (corrupt_id, opens, uuid.uuid4().hex, "[]", "queued", None),
        )
    programs.prepare_one()
    with closing(sqlite3.connect(ws.db)) as db:
        state, error = db.execute(
            "SELECT state,error FROM live_program WHERE event=? AND opens=?", (corrupt_id, opens)
        ).fetchone()
    assert state == "failed" and "event settings are unavailable" in error

    due_opens = int(time.time())
    with closing(sqlite3.connect(ws.db)) as db, db:
        db.execute(
            "INSERT OR REPLACE INTO live_program VALUES(?,?,?,?,?,?)",
            (corrupt_id, due_opens, uuid.uuid4().hex, "[]", "scheduled", None),
        )
    programs.run_due(lambda uid: nullcontext(), lambda *args: True, lambda *args: None, {})
    with closing(sqlite3.connect(ws.db)) as db:
        state, error = db.execute(
            "SELECT state,error FROM live_program WHERE event=? AND opens=?", (corrupt_id, due_opens)
        ).fetchone()
    assert state == "failed" and "event settings are unavailable" in error


def test_restrictive_policy_validates_legacy_actor_upload_defaults(workspace):
    ws = workspace
    admin, admin_headers = invite_admin(ws, "legacy-upload-defaults@example.test")
    with closing(sqlite3.connect(ws.db)) as db:
        member_id = db.execute(
            "SELECT id FROM team_member WHERE email=?", ("legacy-upload-defaults@example.test",)
        ).fetchone()[0]
    policy = ws.client.get("/api/team/sharing-policy", headers=ws.auth)
    assert policy.status_code == 200, policy.get_data(as_text=True)
    policy = policy.get_json()
    rules = policy["rules"]
    rules["admin"]["domains"] = False
    changed = ws.client.put("/api/team/sharing-policy", headers=ws.mut, json={
        "revision": policy["revision"], "rules": rules,
    })
    assert changed.status_code == 200, changed.get_data(as_text=True)
    actor = "team:" + member_id
    with closing(sqlite3.connect(ws.db)) as db, db:
        db.execute(
            "INSERT OR REPLACE INTO library_upload_defaults VALUES(?,?,?)",
            (actor, json.dumps({"visibility": "public"}), "stored-hash"),
        )
    defaults = admin.get("/api/library/upload-defaults", headers=admin_headers)
    assert defaults.status_code == 200, defaults.get_data(as_text=True)
    defaults = defaults.get_json()
    assert defaults["visibility"] == "private"
    assert defaults["embed"] == "disabled" and defaults["domains"] == [] and defaults["download"] is False
    assert defaults["has_password"] is True and defaults["upload_metadata"] == {}
    uploaded = admin.post("/api/library/uploads", headers=admin_headers, data={
        "file": (io.BytesIO(ws.clip), "Partial actor default.mp4"),
        "upload_id": str(uuid.uuid4()),
    })
    assert uploaded.status_code == 201, uploaded.get_data(as_text=True)
    assert uploaded.get_json()["visibility"] == "private"

    invalid = json.dumps({
        "visibility": "public", "embed": "bogus", "domains": "not-a-list", "download": "yes",
        "upload_metadata": {"license": "cc0"},
    })
    with closing(sqlite3.connect(ws.db)) as db, db:
        db.execute("UPDATE library_upload_defaults SET settings=? WHERE actor=?", (invalid, actor))
    defaults = admin.get("/api/library/upload-defaults", headers=admin_headers)
    assert defaults.status_code == 200, defaults.get_data(as_text=True)
    defaults = defaults.get_json()
    assert defaults["visibility"] == "private"
    assert defaults["embed"] == "disabled" and defaults["domains"] == [] and defaults["download"] is False
    assert defaults["has_password"] is True and defaults["upload_metadata"] == {"license": "cc0"}
    uploaded = admin.post("/api/library/uploads", headers=admin_headers, data={
        "file": (io.BytesIO(ws.clip), "Invalid actor default.mp4"),
        "upload_id": str(uuid.uuid4()),
    })
    assert uploaded.status_code == 201, uploaded.get_data(as_text=True)
    assert uploaded.get_json()["visibility"] == "private"


def test_public_catalog_tolerates_corrupt_staff_picks(workspace):
    ws = workspace
    work = upload_video(ws, "Staff picks catalog work")
    deep_json = "[" * 5000 + "]" * 5000
    malformed = "{not-json"
    with closing(sqlite3.connect(ws.db)) as db, db:
        db.execute(
            "INSERT OR REPLACE INTO public_staff_picks VALUES(1,?,?)",
            ("valid-picks", json.dumps([["work", work]])),
        )
    picks = ws.client.get("/watch/picks")
    assert picks.status_code == 200, picks.get_data(as_text=True)
    assert f"/watch/work/{work}" in picks.get_data(as_text=True)

    for index, raw in enumerate((
        deep_json,
        malformed,
        "{}",
        json.dumps([["work", work, "extra"]]),
        json.dumps([["work", 1]]),
    )):
        with closing(sqlite3.connect(ws.db)) as db, db:
            db.execute(
                "INSERT OR REPLACE INTO public_staff_picks VALUES(1,?,?)",
                (f"corrupt-picks-{index}", raw),
            )
        catalog = ws.client.get("/")
        assert catalog.status_code == 200, catalog.get_data(as_text=True)
        assert f"/watch/work/{work}" in catalog.get_data(as_text=True)
        picks = ws.client.get("/watch/picks")
        assert picks.status_code == 200, picks.get_data(as_text=True)
        editor = ws.client.get("/api/watch/staff-picks", headers=ws.auth)
        assert editor.status_code == 200, editor.get_data(as_text=True)
        assert editor.get_json()["revision"] == "" and editor.get_json()["items"] == []
