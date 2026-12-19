"""Check inherited editorial defaults on real new videos and public Watch."""

from contextlib import ExitStack
import json
import secrets
from uuid import uuid4

from playwright.sync_api import expect, sync_playwright
from werkzeug.serving import make_server

from browser import chromium
from installed_editing import fixture
from institution import create_app
from test_drive_import import QuietHandler, service_worker


UPLOAD = "/api/library/uploads"
DEFAULTS = "/api/library/upload-defaults"
PUBLIC = dict(visibility="public", embed="anywhere", domains=[], download=False)
FIELDS = ("rating", "license", "allow_public_comments")


def metadata(details):
    return tuple(details[key] for key in FIELDS)


def test_metadata_defaults_and_folder_inheritance(tmp_path, monkeypatch):
    monkeypatch.setenv("CUEPORCH_PUBLIC_URL", "")
    monkeypatch.setattr("institution.library_worker.start", lambda *args, **kwargs: None)
    root = tmp_path / "collection"
    (root / "objects").mkdir(parents=True)
    (root / "manifest.json").write_text('{"institution":"Station","schema":1,"works":[]}', encoding="utf-8")
    source = tmp_path / "source.mp4"
    fixture(source)
    operator = secrets.token_urlsafe(32)
    app = create_app(root, tmp_path / "workspace.sqlite", operator, "Station")
    with ExitStack() as stack, sync_playwright() as playwright, chromium(playwright) as browser:
        for name, stop in app.extensions.items():
            if name.startswith("stop_") and callable(stop):
                stack.callback(stop)
        server = make_server("127.0.0.1", 0, app, threaded=True, request_handler=QuietHandler)
        stack.enter_context(service_worker(server))
        base = f"http://127.0.0.1:{server.server_port}"
        page = browser.new_page()
        page.set_default_timeout(8000)
        page.add_init_script(f"sessionStorage.setItem('cueporchOperator', {json.dumps(operator)});")
        api = playwright.request.new_context(base_url=base, extra_http_headers={"Authorization": f"Bearer {operator}"})
        original = source.read_bytes()

        def upload(name, folder="", identity=None, **settings):
            return api.post(UPLOAD, multipart=dict(
                file={"name": name + ".mp4", "mimeType": "video/mp4", "buffer": original},
                upload_id=identity or str(uuid4()), folder=folder,
                **{key: json.dumps(value) for key, value in settings.items()},
            ))

        def details(uid):
            response = api.get(f"/api/library/work/{uid}/details")
            assert response.ok, response.text()
            return response.json()

        def folder(name, parent=None):
            created = api.post("/api/library/folders", data=dict(name=name, parent=parent, color="#38628f"))
            assert created.ok, created.text()
            return created.json()["id"]

        unified_theme = "Unified upload theme"
        created_theme = api.post(
            "/api/presets",
            headers={
                "X-CuePorch-Team": "1",
                "Authorization": f"Bearer {operator}",
            },
            data={
                "kind": "theme",
                "name": unified_theme,
                "settings": {"theme": "dark", "background": "#123456", "font": "mono"},
            },
        )
        assert created_theme.status == 201, created_theme.text()

        assert api.put(DEFAULTS, data=PUBLIC).ok
        existing = upload("Earlier edition")
        assert existing.status == 201, existing.text()
        old_id = existing.json()["id"]
        old = details(old_id)
        assert metadata(old) == ("unrated", None, True)

        page.goto(base + "/operator/library")
        page.get_by_role("button", name="Load library").click()
        page.get_by_role("button", name="Upload defaults").click()
        dialog = page.get_by_role("dialog", name="Your upload defaults")
        dialog.get_by_label("Content rating").select_option("mature")
        dialog.get_by_label("Copyright license").select_option("by-sa")
        dialog.get_by_label("Public comments").select_option("false")
        theme_select = dialog.get_by_label("Page theme preset")
        assert unified_theme in theme_select.locator("option").all_text_contents()
        theme_select.select_option(label=unified_theme)
        dialog.get_by_role("button", name="Save upload metadata").click()
        expect(dialog.get_by_role("status")).to_have_text("Upload metadata saved for new videos.")
        dialog.get_by_role("button", name="Close").click()
        saved_defaults = api.get(DEFAULTS).json()
        assert saved_defaults["visibility"] == "public"
        assert saved_defaults["upload_metadata"]["theme_preset"] == unified_theme
        assert unified_theme in saved_defaults["appearance_presets"]["theme"]
        assert details(old_id) == old

        actor = upload("Series edition")
        assert actor.status == 201, actor.text()
        actor_id = actor.json()["id"]
        assert metadata(details(actor_id)) == ("mature", "by-sa", False)
        actor_appearance = api.get(f"/api/library/work/{actor_id}/appearance/watch").json()["settings"]
        assert (actor_appearance["theme"], actor_appearance["background"]) == ("dark", "#123456")

        parent = folder("Station Programs")
        child = folder("Nightly programs", parent)
        parent_policy = f"/api/library/folders/{parent}/privacy"
        child_policy = f"/api/library/folders/{child}/privacy"
        assert api.put(parent_policy, data=PUBLIC | {"enabled": True}).ok
        page.get_by_role("button", name="Load library").click()
        page.get_by_role("navigation", name="Folders").get_by_role("button", name="Station Programs").click()
        page.get_by_role("button", name="Folder privacy").click()
        folder_dialog = page.get_by_role("dialog", name="Folder privacy")
        folder_dialog.get_by_label("Content rating").select_option("all")
        folder_dialog.get_by_label("Copyright license").select_option("cc0")
        folder_theme = folder_dialog.get_by_label("Page theme preset")
        assert unified_theme in folder_theme.locator("option").all_text_contents()
        folder_theme.select_option(label=unified_theme)
        folder_dialog.get_by_role("button", name="Save upload metadata").click()
        expect(folder_dialog.get_by_role("status")).to_have_text("Upload metadata saved for new videos.")
        folder_dialog.get_by_role("button", name="Close").click()
        parent_saved = api.get(parent_policy).json()
        assert parent_saved["upload_metadata"]["theme_preset"] == unified_theme
        assert unified_theme in parent_saved["appearance_presets"]["theme"]
        assert api.put(child_policy, data={"upload_metadata": {"allow_public_comments": True}}).ok
        effective = api.get(child_policy).json()
        assert effective["inherited"] and effective["settings"]["visibility"] == "public"
        assert metadata(effective["effective_upload_metadata"]) == ("all", "cc0", True)
        assert effective["effective_upload_metadata"]["theme_preset"] == unified_theme

        identity = str(uuid4())
        inherited = upload("Folder edition", child, identity)
        assert inherited.status == 201, inherited.text()
        folder_id = inherited.json()["id"]
        assert metadata(details(folder_id)) == ("all", "cc0", True)

        page.reload()
        page.get_by_role("button", name="Load library").click()
        page.get_by_role("button", name="Upload", exact=True).click()
        dialog = page.get_by_role("dialog", name="Upload files")
        dialog.get_by_label("Upload to").select_option(child)
        expect(dialog.locator("#uploadVisibility")).to_contain_text("Folder privacy: public")
        expect(dialog.get_by_text("Customize privacy for these videos")).to_be_hidden()
        dialog.get_by_text("Customize video defaults").click()
        dialog.get_by_label("Copyright license").select_option("")
        dialog.get_by_label("Public comments").select_option("false")
        dialog.get_by_label("Choose files").set_input_files({
            "name": "Explicit episode.mp4", "mimeType": "video/mp4", "buffer": original,
        })
        with (
            page.expect_response(lambda response: response.url == base + UPLOAD) as result,
            page.expect_response(lambda response: response.url.endswith("/release")) as release,
        ):
            dialog.get_by_role("button", name="Upload selected files").click()
        assert result.value.status == 201 and result.value.json()["visibility"] == "private"
        assert release.value.ok and release.value.json()["visibility"] == "public"
        explicit_id = result.value.json()["id"]
        assert metadata(details(explicit_id)) == ("all", None, False)

        assert api.put(parent_policy, data={"upload_metadata": {"rating": "mature", "license": "by"}}).ok
        assert upload("Folder edition", child, identity).status == 200
        assert metadata(details(folder_id)) == ("all", "cc0", True)
        assert metadata(details(explicit_id)) == ("all", None, False)
        assert upload("Invalid metadata", upload_metadata={"license": "unknown"}).status == 400
        assert api.put(child_policy, data={"upload_metadata": {"allow_public_comments": 1}}).status == 400
        assert metadata(api.get(child_policy).json()["effective_upload_metadata"]) == ("mature", "by", True)

        crew = app.test_client()
        team = {"X-CuePorch-Team": "1", "Authorization": "Bearer team-session"}
        invitation = api.post("/api/team/invitations", headers={"X-CuePorch-Team": "1"},
                              data={"email": "crew@example.test", "role": "contributor"})
        assert invitation.status == 201, invitation.text()
        assert crew.post("/api/team/join", headers=team, json={
            "invitation": invitation.json()["path"].split("#")[1], "name": "Crew", "password": "Upload defaults crew passphrase",
        }).status_code == 201
        assert crew.put(DEFAULTS, headers=team, json={"upload_metadata": {"license": "cc0"}}).status_code == 403
        with source.open("rb") as stream:
            attempted = crew.post("/api/team/uploads", headers=team, data={
                "upload_metadata": json.dumps({"license": "cc0"}), "upload_id": str(uuid4()), "file": (stream, "Crew.mp4"),
            })
        assert attempted.status_code == 403

        with browser.new_context() as viewer:
            marker = {"X-CuePorch-Viewer": "1"}
            assert viewer.request.post(base + "/api/viewer/signup", headers=marker, data={
                "email": "viewer@example.test", "name": "Viewer", "password": "Upload metadata demo password",
            }).status == 201
            viewer_page = viewer.new_page()
            viewer_page.goto(f"{base}/watch/work/{actor_id}")
            expect(viewer_page.get_by_text("Creative Commons BY-SA", exact=True)).to_be_visible()
            expect(viewer_page.get_by_text("Mature audiences", exact=True)).to_be_visible()
            expect(viewer_page.locator("[data-watch-comments]")).to_have_count(0)
            assert viewer_page.locator("video").evaluate("async v=>{ v.muted=true; await v.play(); return v.videoWidth; }") == 256
            for uid, expected in ((actor_id, 404), (folder_id, 201), (old_id, 201)):
                comments = f"{base}/api/viewer/comments/work/{uid}"
                assert viewer.request.post(comments, headers=marker, data={"body": "Viewer feedback"}).status == expected
            endpoint = f"/api/library/work/{actor_id}/details"
            assert api.put(endpoint, data=details(actor_id) | {"allow_public_comments": True}).ok
            assert viewer.request.post(f"{base}/api/viewer/comments/work/{actor_id}", headers=marker,
                                       data={"body": "Comments reopened for this work"}).status == 201

        assert api.put(DEFAULTS, data=PUBLIC | {"visibility": "unlisted"}).ok
        assert metadata(api.get(DEFAULTS).json()["upload_metadata"]) == ("mature", "by-sa", False)
