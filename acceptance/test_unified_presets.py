"""Unified preset lifecycle across embed, watch, theme, registration, review and upload."""

import base64
import hashlib
import io
import json
import secrets
import sqlite3
import uuid
from contextlib import ExitStack, closing
from types import SimpleNamespace

from PIL import Image
import pytest
from werkzeug.security import check_password_hash

import institution
from export_institution import export
from installed_editing import fixture


LOGIN_HEADERS = {"X-CuePorch-Team": "1"}
PUBLIC = {"visibility": "public", "embed": "anywhere", "domains": [], "download": False}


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
    assert appearance(folder_work)["background"] == "#222222"
    assert appearance(folder_work)["show_title"] is True and appearance(folder_work)["theme"] == "light"
    assert appearance(item)["background"] == "#333333"
    apply(theme_folder["id"], theme_folder["revision"], "folder", parent)
    assert appearance(folder_work)["background"] == "#666666"
    assert appearance(folder_work)["theme"] == "dark" and appearance(folder_work)["show_title"] is True
    assert appearance(item)["background"] == "#333333"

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
    migrated = fetch("watch")
    migrated_row = next(preset for preset in migrated if preset["name"] == "MÉLANGE")
    with closing(sqlite3.connect(ws.db)) as db, db:
        db.execute(
            "UPDATE workspace_preset SET legacy_key=? WHERE id=?",
            ("appearance:watch:mélange", migrated_row["id"]),
        )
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
