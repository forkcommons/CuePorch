"""Exercise the unified six-kind preset lifecycle on a running packaged server."""

import base64
import hashlib
import io
import json
import tempfile
import uuid
from pathlib import Path

from PIL import Image
from installed_editing import fixture
from playwright.sync_api import expect
import requests


KINDS = ("embed", "watch", "theme", "registration", "review", "upload")
PUBLIC = {"visibility": "public", "embed": "anywhere", "domains": [], "download": False}


def check_unified_presets(browser, base, auth):
    credential = auth["Authorization"].split(" ", 1)[1]

    def api(method, path, *, mutation=False, **arguments):
        headers = dict(auth)
        if mutation:
            headers["X-CuePorch-Team"] = "1"
        return requests.request(method, base + path, headers=headers, timeout=60, **arguments)

    assert requests.get(base + "/api/presets", timeout=10).status_code == 403
    assert api("POST", "/api/presets", json={
        "kind": "watch", "name": "Rejected preset", "settings": {"theme": "dark"},
    }).status_code == 403
    listing = api("GET", "/api/presets")
    assert listing.status_code == 200
    cache_control = {token.strip().lower() for token in listing.headers.get("Cache-Control", "").split(",")}
    assert {"private", "no-store"} <= cache_control

    image_stream = io.BytesIO()
    Image.new("RGB", (20, 20), "#164e5a").save(image_stream, "PNG")
    artwork = image_stream.getvalue()
    digest = hashlib.sha256(artwork).hexdigest()
    logo_response = api(
        "POST", "/api/review-logos", mutation=True,
        files={"logo": ("installed-preset.png", artwork, "image/png")},
    )
    assert logo_response.status_code == 201, logo_response.text
    assert logo_response.json()["logo"] == digest

    def create_folder(name, parent=None):
        payload = {"name": name, "color": "#38628f"}
        if parent:
            payload["parent"] = parent
        response = api("POST", "/api/library/folders", mutation=True, json=payload)
        assert response.status_code == 201, response.text
        return response.json()["id"]

    def create_preset(kind, name, settings, **extra):
        response = api("POST", "/api/presets", mutation=True,
                       json={"kind": kind, "name": name, "settings": settings, **extra})
        assert response.status_code == 201, response.text
        return response.json()

    def update_preset(preset, **body):
        response = api("PUT", "/api/presets/" + preset["id"], mutation=True,
                       json={"revision": preset["revision"], **body})
        assert response.status_code == 200, response.text
        return response.json()

    def set_default(preset, **extra):
        response = api("POST", "/api/presets/" + preset["id"] + "/default", mutation=True,
                       json={"revision": preset["revision"], **extra})
        assert response.status_code == 200, response.text
        return response.json()

    def apply_preset(preset, scope, target, **extra):
        response = api("POST", "/api/presets/" + preset["id"] + "/apply", mutation=True,
                       json={"revision": preset["revision"], "scope": scope, "target": target, **extra})
        assert response.status_code == 200, response.text
        result = response.json()
        assert result["applied"] is True
        return result

    def export_preset(preset):
        response = api("GET", "/api/presets/" + preset["id"] + "/export")
        assert response.status_code == 200, response.text
        return response.json()

    def import_preset(package, **extra):
        return api("POST", "/api/presets/import", mutation=True, json=package | extra)

    def delete_preset(preset):
        response = api("DELETE", "/api/presets/" + preset["id"], mutation=True,
                       json={"revision": preset["revision"]})
        assert response.status_code == 204, response.text

    def list_presets(kind):
        response = api("GET", "/api/presets", params={"kind": kind})
        assert response.status_code == 200, response.text
        return response.json()

    def delete_current(preset_id):
        current = api("GET", "/api/presets/" + preset_id)
        if current.status_code == 200:
            delete_preset(current.json())

    def asset_fields(kind, settings):
        if kind in ("embed", "watch", "theme"):
            return {"logo"} if settings.get("logo") else set()
        if kind == "registration":
            appearance = settings.get("appearance") or {}
            return {field for field in ("logo", "background_image") if appearance.get(field)}
        if kind == "review":
            return {"logo"} if settings.get("logo") else set()
        return set()

    def conflicting_settings(kind, settings):
        values = dict(settings)
        if kind in ("embed", "watch", "theme"):
            values["background"] = "#445566"
        elif kind == "registration":
            values["heading"] = "Installed conflicting heading"
        elif kind == "review":
            values["dark"] = not values["dark"]
        else:
            values["download"] = not values["download"]
        return values

    with tempfile.TemporaryDirectory() as temporary:
        clip = Path(temporary) / "installed-preset.mp4"
        fixture(clip)

        def upload_video(title, folder="", privacy=PUBLIC):
            data = {"upload_id": str(uuid.uuid4()), "folder": folder}
            if privacy is not None:
                data["privacy"] = json.dumps(privacy)
            with clip.open("rb") as stream:
                response = api(
                    "POST", "/api/library/uploads", mutation=True, data=data,
                    files={"file": (title + ".mp4", stream, "video/mp4")},
                )
            assert response.status_code == 201, response.text
            return response.json()["id"]

        parent = create_folder("Installed preset programs")
        child = create_folder("Installed preset nightly", parent)
        item_title = "Installed preset item"
        work_item = upload_video(item_title, child)
        work_folder = upload_video("Installed preset folder edition", child)
        work_outside = upload_video("Installed preset outside edition")

        def create_review_link(work_id, name):
            response = api("POST", f"/api/library/work/{work_id}/review-links", mutation=True,
                           json={"name": name})
            assert response.status_code == 201, response.text
            return response.json()

        create_review_link(work_item, "Installed existing item review")
        create_review_link(work_folder, "Installed existing folder review")

        def lifecycle(kind, create_settings, edit_settings, *, password=None, create_extra=None,
                      effects, fallback):
            name = "Installed " + kind
            created = create_preset(kind, name, create_settings, **(create_extra or {}))
            protected = bool(create_extra and create_extra.get("requires_new_password"))
            assert created["requires_new_password"] is protected
            stale = api(
                "PUT", "/api/presets/" + created["id"], mutation=True,
                json={"revision": "stale", "name": name, "settings": edit_settings},
            )
            assert stale.status_code == 409
            edit_name = "Installed " + kind + " edited"
            edited = update_preset(created, name=edit_name, settings=edit_settings)
            assert edited["name"] == edit_name and edited["revision"] != created["revision"]

            duplicate_response = api(
                "POST", "/api/presets/" + edited["id"] + "/duplicate", mutation=True,
                json={"revision": edited["revision"]},
            )
            assert duplicate_response.status_code == 201, duplicate_response.text
            duplicate = duplicate_response.json()
            assert duplicate["name"] == edit_name + " copy"
            assert duplicate["workspace_default"] is False

            if protected:
                denied = api(
                    "POST", "/api/presets/" + edited["id"] + "/default", mutation=True,
                    json={"revision": edited["revision"]},
                )
                assert denied.status_code == 400, denied.text
            default_extra = {"password": password} if protected else {}
            defaulted = set_default(edited, **default_extra)
            assert defaulted["workspace_default"] is True
            assert defaulted["requires_new_password"] is protected
            for scope, target in (("work", work_item), ("folder", parent)):
                apply_preset(defaulted, scope, target, **default_extra)
            effects()

            package = export_preset(defaulted)
            assert package["version"] == 1 and package["kind"] == kind
            record = package["record"]
            assert record["name"] == edit_name
            assert record["settings"] == defaulted["settings"]
            assert record["requires_new_password"] is protected
            raw = json.dumps(package)
            assert "password_hash" not in raw and '"actor"' not in raw
            if password:
                assert password not in raw
            fields = asset_fields(kind, record["settings"])
            assert set(package["assets"]) == fields
            for asset in package["assets"].values():
                assert asset["sha256"] == digest
                assert base64.b64decode(asset["data"]) == artwork

            if fields:
                tampered = json.loads(json.dumps(package))
                field = next(iter(tampered["assets"]))
                tampered["assets"][field]["data"] = base64.b64encode(b"tampered").decode()
                tampered["record"]["name"] = edit_name + " tampered"
                rejected = import_preset(tampered, replace=False)
                assert rejected.status_code == 400, rejected.text
                assert "checksum" in rejected.text.lower()

            imported_package = json.loads(json.dumps(package))
            imported_name = edit_name + " imported"
            imported_package["record"]["name"] = imported_name
            imported_extra = {"replace": False}
            if protected:
                missing = import_preset(imported_package, replace=False, default=True)
                assert missing.status_code == 400, missing.text
                assert "password" in missing.text.lower()
                imported_extra["password"] = password
            conflicting = json.loads(json.dumps(package))
            conflicting["record"]["name"] = edit_name
            conflicting["record"]["settings"] = conflicting_settings(kind, record["settings"])
            conflict = import_preset(conflicting, replace=False, **default_extra)
            assert conflict.status_code == 409, conflict.text
            imported = import_preset(imported_package, **imported_extra)
            assert imported.status_code == 200, imported.text
            imported_preset = imported.json()["preset"]
            assert imported_preset["name"] == imported_name
            assert imported_preset["workspace_default"] is False
            assert api("GET", "/api/presets/" + imported_preset["id"]).status_code == 200

            stale_delete = api(
                "DELETE", "/api/presets/" + defaulted["id"], mutation=True,
                json={"revision": "stale"},
            )
            assert stale_delete.status_code == 409
            delete_current(defaulted["id"])
            assert api("GET", "/api/presets/" + defaulted["id"]).status_code == 404
            remaining = list_presets(kind)
            assert defaulted["id"] not in {preset["id"] for preset in remaining["presets"]}
            assert remaining["defaults"].get(kind) != defaulted["id"]
            fallback()
            delete_current(duplicate["id"])
            delete_current(imported_preset["id"])

        def embed_effects():
            item = api("GET", f"/api/library/work/{work_item}/appearance/embed").json()
            assert item["is_default"] is False
            assert item["settings"]["background"] == "#102030"
            assert item["settings"]["show_title"] is True and item["settings"]["logo"] == digest
            folder = api("GET", f"/api/library/work/{work_folder}/appearance/embed").json()
            assert folder["settings"]["background"] == "#102030"
            assert folder["settings"]["show_title"] is True
            outside = api("GET", f"/api/library/work/{work_outside}/appearance/embed").json()
            assert outside["settings"]["background"] == "#102030"
            embedded = requests.get(
                base + f"/embed/work/{work_item}", headers={"Sec-Fetch-Dest": "iframe"}, timeout=10
            )
            assert embedded.status_code == 200
            assert 'data-theme="dark"' in embedded.text
            assert "--viewer-background:#102030" in embedded.text

        def embed_fallback():
            folder = api("GET", f"/api/library/work/{work_folder}/appearance/embed").json()
            assert folder["settings"]["background"] == "#f5f5ee"
            assert folder["settings"]["theme"] == "light"

        lifecycle(
            "embed",
            {"theme": "dark", "background": "#101820", "text": "#f5f5ee", "show_title": False,
             "logo": digest},
            {"theme": "dark", "background": "#102030", "text": "#f5f5ee", "show_title": True,
             "logo": digest},
            effects=embed_effects,
            fallback=embed_fallback,
        )

        def watch_effects():
            item = api("GET", f"/api/library/work/{work_item}/appearance/watch").json()
            assert item["is_default"] is False
            assert item["settings"]["background"] == "#102030"
            assert item["settings"]["show_title"] is False and item["settings"]["theme"] == "dark"
            assert item["settings"]["logo"] == digest
            outside = api("GET", f"/api/library/work/{work_outside}/appearance/watch").json()
            assert outside["settings"]["background"] == "#102030"
            watched = requests.get(base + f"/watch/work/{work_item}", timeout=10)
            assert watched.status_code == 200
            assert 'data-theme="dark"' in watched.text
            assert "--viewer-background:#102030" in watched.text

        def watch_fallback():
            folder = api("GET", f"/api/library/work/{work_folder}/appearance/watch").json()
            assert folder["settings"]["background"] == "#f5f5ee"
            assert folder["settings"]["theme"] == "light"

        lifecycle(
            "watch",
            {"theme": "dark", "background": "#101820", "text": "#f5f5ee", "show_title": True,
             "logo": digest},
            {"theme": "dark", "background": "#102030", "text": "#f5f5ee", "show_title": False,
             "logo": digest},
            effects=watch_effects,
            fallback=watch_fallback,
        )

        def theme_effects():
            item = api("GET", f"/api/library/work/{work_item}/appearance/watch").json()
            assert item["settings"]["background"] == "#331155"
            assert item["settings"]["theme"] == "dark" and item["settings"]["font"] == "sans"
            assert item["settings"]["show_chrome"] is True and item["settings"]["ambient"] is False
            assert item["settings"]["logo"] == digest
            folder = api("GET", f"/api/library/work/{work_folder}/appearance/watch").json()
            assert folder["settings"]["background"] == "#331155" and folder["settings"]["font"] == "sans"
            outside = api("GET", f"/api/library/work/{work_outside}/appearance/watch").json()
            assert outside["settings"]["background"] == "#331155"
            assert outside["settings"]["show_chrome"] is True
            watched = requests.get(base + f"/watch/work/{work_item}", timeout=10)
            assert watched.status_code == 200
            assert 'data-theme="dark"' in watched.text and 'data-font="sans"' in watched.text
            assert "--viewer-background:#331155" in watched.text

        def theme_fallback():
            outside = api("GET", f"/api/library/work/{work_outside}/appearance/watch").json()
            assert outside["settings"]["background"] == "#f5f5ee"
            assert outside["settings"]["theme"] == "light"

        lifecycle(
            "theme",
            {"theme": "dark", "background": "#221143", "text": "#f5f5ee", "font": "mono",
             "show_chrome": False, "ambient": True, "logo": digest},
            {"theme": "dark", "background": "#331155", "text": "#f5f5ee", "font": "sans",
             "show_chrome": True, "ambient": False, "logo": digest},
            effects=theme_effects,
            fallback=theme_fallback,
        )

        def registration_effects():
            item = api("GET", f"/api/library/work/{work_item}/registration").json()
            assert item["revision"] is not None
            assert item["settings"]["enabled"] is True
            assert item["settings"]["heading"] == "Installed overnight form"
            assert item["settings"]["appearance"]["background"] == "#654321"
            assert item["settings"]["appearance"]["logo"] == digest
            assert item["settings"]["appearance"]["background_image"] == digest
            for work_id in (work_folder, work_outside):
                payload = api("GET", f"/api/library/work/{work_id}/registration").json()
                assert payload["revision"] is not None
                assert payload["settings"]["enabled"] is True
                assert payload["settings"]["heading"] == "Installed overnight form"
            watched = requests.get(base + f"/watch/work/{work_item}", timeout=10)
            assert watched.status_code == 200 and "Installed overnight form" in watched.text

        def registration_fallback():
            for work_id in (work_folder, work_outside):
                payload = api("GET", f"/api/library/work/{work_id}/registration").json()
                assert payload["revision"] is None
                assert payload["settings"]["enabled"] is False
                assert payload["settings"]["heading"] == "Register to watch"

        lifecycle(
            "registration",
            {"enabled": True, "heading": "Installed registration", "description": "Join the audience",
             "privacy_url": "https://station.example.test/privacy", "first_name": "optional",
             "last_name": "optional",
             "appearance": {"logo": digest, "background_image": digest, "background": "#123456",
                            "overlay": "#ffffff", "opacity": 40, "alignment": "center"}},
            {"enabled": True, "heading": "Installed overnight form",
             "description": "Join the overnight audience",
             "privacy_url": "https://station.example.test/overnight", "first_name": "required",
             "last_name": "off",
             "appearance": {"logo": digest, "background_image": digest, "background": "#654321",
                            "overlay": "#eeeeee", "opacity": 60, "alignment": "start"}},
            effects=registration_effects,
            fallback=registration_fallback,
        )

        review_password = "Installed review password 2026"

        def review_effects():
            defaults = api("GET", "/api/review-defaults").json()
            assert defaults["auto_create"] is True and defaults["allow_download"] is True
            assert defaults["allow_versions"] is False and defaults["dark"] is True
            assert defaults["show_other_videos"] is True and defaults["allow_comment"] is True
            assert defaults["logo"] == digest and defaults["password"] is True
            for work_id in (work_item, work_folder):
                links = api("GET", f"/api/library/work/{work_id}/review-links").json()
                assert links[0]["allow_download"] == 1 and links[0]["allow_versions"] == 0
                assert links[0]["dark"] is True and links[0]["show_other_videos"] is True
                assert links[0]["allow_comment"] is True and links[0]["password"] is True
                assert links[0]["logo"] == digest
            inherited = create_review_link(work_outside, "Installed inherited review")
            assert inherited["allow_download"] == 1 and inherited["allow_versions"] == 0
            assert inherited["dark"] is True and inherited["password"] is True
            auto = upload_video("Installed auto review edition")
            links = api("GET", f"/api/library/work/{auto}/review-links").json()
            assert len(links) == 1 and links[0]["dark"] is True and links[0]["password"] is True

        def review_fallback():
            defaults = api("GET", "/api/review-defaults").json()
            assert defaults["auto_create"] is False and defaults["allow_download"] is False
            assert defaults["allow_versions"] is False and defaults["dark"] is False
            assert defaults["password"] is False
            fresh = create_review_link(work_folder, "Installed built-in review")
            assert fresh["allow_download"] == 0 and fresh["allow_versions"] == 0
            assert fresh["dark"] is False and fresh["password"] is False

        lifecycle(
            "review",
            {"auto_create": True, "allow_versions": True, "allow_download": False, "dark": True,
             "show_other_videos": True, "allow_comment": False, "lifetime_seconds": 7200,
             "logo": digest},
            {"auto_create": True, "allow_versions": False, "allow_download": True, "dark": True,
             "show_other_videos": True, "allow_comment": True, "lifetime_seconds": 14400,
             "logo": digest},
            password=review_password,
            create_extra={"requires_new_password": True},
            effects=review_effects,
            fallback=review_fallback,
        )

        upload_password = "Installed upload password 2026"

        def upload_effects():
            defaults = api("GET", "/api/library/upload-defaults").json()
            assert defaults["visibility"] == "password" and defaults["has_password"] is True
            assert defaults["download"] is True
            assert defaults["upload_metadata"]["rating"] == "all"
            assert defaults["upload_metadata"]["license"] == "cc0"
            assert defaults["upload_metadata"]["allow_public_comments"] is True
            item_privacy = api("GET", f"/api/library/work/{work_item}/privacy").json()
            assert item_privacy["visibility"] == "password" and item_privacy["has_password"] is True
            for work_id in (work_item, work_folder):
                details = api("GET", f"/api/library/work/{work_id}/details").json()
                assert (details["rating"], details["license"], details["allow_public_comments"]) == (
                    "all", "cc0", True
                )
            folder_privacy = api("GET", f"/api/library/folders/{parent}/privacy").json()
            assert folder_privacy["enabled"] is True and folder_privacy["has_password"] is True
            assert folder_privacy["settings"]["visibility"] == "password"
            assert folder_privacy["upload_metadata"]["rating"] == "all"
            assert folder_privacy["upload_metadata"]["license"] == "cc0"
            default_upload = upload_video("Installed default upload edition", privacy=None)
            assert api("GET", f"/api/library/work/{default_upload}/privacy").json()["visibility"] == "password"
            inherited = upload_video("Installed folder upload edition", parent, privacy=None)
            assert api("GET", f"/api/library/work/{inherited}/privacy").json()["visibility"] == "password"
            details = api("GET", f"/api/library/work/{inherited}/details").json()
            assert (details["rating"], details["license"], details["allow_public_comments"]) == (
                "all", "cc0", True
            )

        def upload_fallback():
            defaults = api("GET", "/api/library/upload-defaults").json()
            assert defaults["visibility"] == "private" and defaults["has_password"] is False
            assert defaults["download"] is False and defaults["upload_metadata"] == {}
            fresh = upload_video("Installed built-in upload edition", privacy=None)
            assert api("GET", f"/api/library/work/{fresh}/privacy").json()["visibility"] == "private"

        lifecycle(
            "upload",
            {"visibility": "password", "embed": "disabled", "domains": [], "download": False,
             "upload_metadata": {"rating": "mature", "license": "by-sa",
                                 "allow_public_comments": False}},
            {"visibility": "password", "embed": "disabled", "domains": [], "download": True,
             "upload_metadata": {"rating": "all", "license": "cc0",
                                 "allow_public_comments": True}},
            password=upload_password,
            create_extra={"requires_new_password": True},
            effects=upload_effects,
            fallback=upload_fallback,
        )

        legacy_watch = api(
            "PUT", f"/api/library/work/{work_outside}/appearance/watch", mutation=True,
            json={"theme": "dark", "background": "#123456", "preset_name": "Installed legacy watch"},
        )
        assert legacy_watch.status_code == 200, legacy_watch.text
        watch_listing = list_presets("watch")
        legacy_entry = next(
            preset for preset in watch_listing["presets"] if preset["name"] == "Installed legacy watch"
        )
        assert legacy_entry["settings"]["background"] == "#123456"
        edited_legacy = update_preset(
            legacy_entry, settings={"theme": "light", "background": "#abcdef"},
        )
        assert edited_legacy["settings"]["background"] == "#abcdef"
        legacy_view = api("GET", f"/api/library/work/{work_outside}/appearance/watch").json()
        legacy_preset = next(
            preset for preset in legacy_view["presets"] if preset["name"] == "Installed legacy watch"
        )
        assert legacy_preset["settings"]["background"] == "#abcdef"
        portable = api(
            "GET", "/api/team/presets/export",
            params={"kind": "video_appearance_preset", "surface": "watch",
                    "name": "Installed legacy watch"},
        )
        assert portable.status_code == 200, portable.text
        portable_package = portable.json()
        portable_package["record"]["name"] = "Installed legacy watch imported"
        portable_import = api(
            "POST", "/api/team/presets/import", mutation=True,
            json=portable_package | {"replace": False},
        )
        assert portable_import.status_code == 200, portable_import.text
        imported_watch = next(
            preset for preset in list_presets("watch")["presets"]
            if preset["name"] == "Installed legacy watch imported"
        )
        assert imported_watch["settings"]["background"] == "#abcdef"
        deleted_legacy = api(
            "DELETE", "/api/library/appearance-preset/watch/Installed%20legacy%20watch",
            mutation=True,
        )
        assert deleted_legacy.status_code == 204
        assert all(
            preset["name"] != "Installed legacy watch" for preset in list_presets("watch")["presets"]
        )
        delete_current(imported_watch["id"])
        legacy_form = api(
            "POST", "/api/team/presets/import", mutation=True,
            json={"kind": "viewer_form_preset", "replace": False, "record": {
                "name": "Installed legacy form",
                "settings": {"enabled": True, "heading": "Installed legacy form"},
            }},
        )
        assert legacy_form.status_code == 200, legacy_form.text
        legacy_registration = next(
            preset for preset in list_presets("registration")["presets"]
            if preset["name"] == "Installed legacy form"
        )
        delete_current(legacy_registration["id"])
        legacy_review = api(
            "PUT", "/api/review-defaults", mutation=True,
            json={"auto_create": True, "allow_versions": False, "dark": False},
        )
        assert legacy_review.status_code == 200, legacy_review.text
        review_default = next(
            preset for preset in list_presets("review")["presets"] if preset["workspace_default"]
        )
        assert review_default["settings"]["auto_create"] is True
        assert review_default["settings"]["allow_versions"] is False
        assert review_default["settings"]["dark"] is False
        delete_current(review_default["id"])
        legacy_upload = api(
            "PUT", "/api/library/upload-defaults", mutation=True,
            json={"visibility": "unlisted", "embed": "anywhere", "domains": [], "download": False,
                  "upload_metadata": {"license": "cc0"}},
        )
        assert legacy_upload.status_code == 200, legacy_upload.text
        upload_default = next(
            preset for preset in list_presets("upload")["presets"] if preset["workspace_default"]
        )
        assert upload_default["settings"]["visibility"] == "unlisted"
        assert upload_default["settings"]["upload_metadata"]["license"] == "cc0"
        delete_current(upload_default["id"])
        assert api("GET", "/api/library/upload-defaults").json()["visibility"] == "private"

        ui_seed_settings = {
            "embed": {"theme": "dark", "background": "#111111"},
            "watch": {"theme": "dark", "background": "#222222"},
            "theme": {"theme": "dark", "background": "#333333"},
            "registration": {"enabled": True, "heading": "UI sample registration"},
            "review": {"auto_create": False, "dark": False},
            "upload": {"visibility": "private", "embed": "disabled", "domains": [], "download": False},
        }
        ui_presets = {
            kind: create_preset(kind, "UI " + kind, ui_seed_settings[kind]) for kind in KINDS
        }

        with browser.new_context(viewport={"width": 1280, "height": 900}) as context:
            context.add_init_script(
                f"sessionStorage.setItem('cueporchOperator', {json.dumps(credential)})"
            )
            ui = context.new_page()
            ui.goto(base + "/team/presets")
            expect(ui.get_by_role("heading", name="Presets", exact=True)).to_be_visible()
            expect(ui.locator("#presetManager")).to_be_visible()
            expect(ui.get_by_role("heading", name="UI embed", exact=True)).to_be_visible()
            kind_filter = ui.get_by_label("Filter by kind")
            options = kind_filter.locator("option").evaluate_all(
                "nodes => nodes.map(node => node.value)"
            )
            assert options == ["", *KINDS]
            for kind in KINDS:
                kind_filter.select_option(kind)
                visible = ui.locator("#presetList article[data-kind]").evaluate_all(
                    "nodes => nodes.map(node => node.dataset.kind)"
                )
                assert visible and set(visible) == {kind}
            kind_filter.select_option("")
            visible_kinds = set(ui.locator("#presetList article[data-kind]").evaluate_all(
                "nodes => nodes.map(node => node.dataset.kind)"
            ))
            assert set(KINDS) <= visible_kinds

            ui.get_by_label("Preset kind", exact=True).select_option("theme")
            ui.get_by_label("Preset name").fill("UI Theme Flow")
            ui.get_by_label("Preset settings (JSON)").fill(json.dumps({
                "theme": "dark", "background": "#778899", "font": "mono",
                "show_chrome": True, "logo": digest,
            }))
            ui.get_by_role("button", name="Create preset", exact=True).click()
            expect(ui.locator("#presetStatus")).to_have_text("Preset created.")
            expect(ui.get_by_role("heading", name="UI Theme Flow", exact=True)).to_be_visible()

            ui.get_by_role("button", name="Edit: UI Theme Flow", exact=True).click()
            expect(ui.locator("#presetEditorHeading")).to_have_text("Edit preset")
            ui.get_by_label("Preset name").fill("UI Theme Flow Edited")
            ui.get_by_label("Preset settings (JSON)").fill(json.dumps({
                "theme": "dark", "background": "#8899aa", "font": "sans",
                "show_chrome": True, "logo": digest,
            }))
            ui.get_by_role("button", name="Save preset", exact=True).click()
            expect(ui.locator("#presetStatus")).to_have_text("Preset saved.")
            expect(ui.get_by_role("heading", name="UI Theme Flow Edited", exact=True)).to_be_visible()

            ui.get_by_role("button", name="Duplicate: UI Theme Flow Edited", exact=True).click()
            expect(ui.locator("#presetStatus")).to_have_text("Preset duplicated.")
            expect(ui.get_by_role("heading", name="UI Theme Flow Edited copy", exact=True)).to_be_visible()

            ui.get_by_role("button", name="Set as default: UI Theme Flow Edited", exact=True).click()
            expect(ui.locator("#presetStatus")).to_have_text("Workspace default updated.")
            edit_article = ui.locator("article[data-kind='theme']").filter(
                has=ui.get_by_role("heading", name="UI Theme Flow Edited", exact=True)
            )
            expect(edit_article).to_contain_text("Workspace default")

            ui.get_by_role("button", name="Apply: UI Theme Flow Edited", exact=True).click()
            expect(ui.locator("#presetApplyForm")).to_be_visible()
            work_select = ui.get_by_label("Video", exact=True)
            expect(work_select.locator("option", has_text=item_title)).to_have_count(1)
            work_select.select_option(label=item_title)
            ui.locator("#presetApplyForm").get_by_role("button", name="Apply preset", exact=True).click()
            expect(ui.locator("#presetStatus")).to_have_text("Preset applied.")
            applied_item = api("GET", f"/api/library/work/{work_item}/appearance/watch").json()
            assert applied_item["settings"]["background"] == "#8899aa"
            assert applied_item["settings"]["theme"] == "dark"

            with ui.expect_download() as downloaded:
                ui.get_by_role("button", name="Export: UI Theme Flow Edited", exact=True).click()
            exported = json.loads(Path(downloaded.value.path()).read_text(encoding="utf-8"))
            assert exported["kind"] == "theme"
            assert exported["record"]["name"] == "UI Theme Flow Edited"
            assert exported["assets"]["logo"]["sha256"] == digest
            expect(ui.locator("#presetStatus")).to_have_text("Preset exported.")

            imported_package = json.loads(json.dumps(exported))
            imported_package["record"]["name"] = "UI Theme Imported"
            ui.get_by_label("Preset file").set_input_files({
                "name": "ui-theme-import.json", "mimeType": "application/json",
                "buffer": json.dumps(imported_package).encode(),
            })
            ui.get_by_role("button", name="Import preset", exact=True).click()
            expect(ui.locator("#presetStatus")).to_have_text("Preset imported.")
            expect(ui.get_by_role("heading", name="UI Theme Imported", exact=True)).to_be_visible()

            ui.get_by_role("button", name="Delete: UI Theme Imported", exact=True).click()
            expect(ui.locator("#presetStatus")).to_have_text("Preset deleted.")
            expect(ui.get_by_role("heading", name="UI Theme Imported", exact=True)).to_have_count(0)
            ui.get_by_role("button", name="Delete: UI Theme Flow Edited copy", exact=True).click()
            expect(ui.locator("#presetStatus")).to_have_text("Preset deleted.")
            ui.get_by_role("button", name="Delete: UI Theme Flow Edited", exact=True).click()
            expect(ui.locator("#presetStatus")).to_have_text("Preset deleted.")

        for preset in ui_presets.values():
            delete_current(preset["id"])

    return dict(
        six_kinds=list(KINDS),
        create_edit_duplicate_default_apply_export_import_delete=True,
        workspace_and_folder_precedence=True,
        delete_fallback=True,
        legacy_endpoints_compatible=True,
        management_ui_verified=True,
        secret_scrubbing=True,
        asset_checksum_validation=True,
        artwork_sha256=digest,
        anonymous_access_refused=True,
    )
