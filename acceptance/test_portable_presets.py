import base64
import hashlib
import json
import secrets
import sqlite3
from contextlib import ExitStack, closing
from io import BytesIO

import pytest
from PIL import Image
from playwright.sync_api import expect, sync_playwright
from werkzeug.security import check_password_hash

import institution
from browser import chromium
from export_institution import export
from installed_brand_kits import FIXTURE_FONT, PROBE
import library_registration
from media_tools import LOCAL_FFMPEG, run_media
from test_studio_scripts import serve


def test_browser_transfers_workspace_preset_families(tmp_path, monkeypatch):
    monkeypatch.setenv("CUEPORCH_PUBLIC_URL", "")
    monkeypatch.setattr(institution.library_worker, "start", lambda *args: lambda: None)
    artwork = BytesIO()
    Image.new("RGB", (20, 20), "#164e5a").save(artwork, "PNG")
    image = artwork.getvalue()
    digest = hashlib.sha256(image).hexdigest()
    with ExitStack() as cleanup, sync_playwright() as playwright, chromium(playwright) as browser:
        def installation(name):
            collection = tmp_path / name
            (collection / "objects").mkdir(parents=True)
            (collection / "manifest.json").write_text(json.dumps(dict(schema=1, institution=name, works=[])))
            database = tmp_path / (name + ".sqlite")
            token = secrets.token_urlsafe(32)
            app = institution.create_app(collection, database, token, name)
            for key, stop in app.extensions.items():
                if key.startswith("stop_") and callable(stop):
                    cleanup.callback(stop)
            page = browser.new_page()
            page.add_init_script(f"sessionStorage.setItem('cueporchOperator', {json.dumps(token)})")
            page.goto(serve(cleanup, app) + "/operator/presets")
            return database, app.test_client(), {"Authorization": "Bearer " + token, "X-CuePorch-Team": "1"}, page

        source, _, _, sender = installation("source")
        destination, client, auth, receiver = installation("destination")
        secret = "original station password"
        with closing(sqlite3.connect(source)) as db, db:
            db.execute("INSERT INTO review_logo VALUES (?,?,?)", (digest, "image/png", image))
            for surface in ("watch", "embed"):
                db.execute("INSERT INTO video_appearance_preset VALUES (?,?,?)",
                           (surface, "Festival", json.dumps(dict(theme="dark", logo=digest))))
            form = library_registration.DEFAULT | dict(enabled=True, appearance=dict(logo=digest, background_image=digest))
            db.execute("INSERT INTO viewer_form_preset VALUES (?,?)", ("Festival", json.dumps(form)))
            db.execute("INSERT INTO review_defaults VALUES (1,?,?)",
                       (json.dumps(dict(auto_create=True, allow_versions=True, logo=digest)), secret))
            db.execute("INSERT INTO library_upload_defaults VALUES (?,?,?)",
                       ("operator", json.dumps(dict(visibility="password", embed="disabled", download=False)), secret))
        assert client.put("/api/review-defaults", headers=auth, json={"auto_create": False, "dark": True}).status_code == 200
        assert client.put("/api/library/upload-defaults", headers=auth,
                          json={"upload_metadata": {"allow_public_comments": False}}).status_code == 200
        sender.reload()
        family_labels = ("Watch appearance and page theme · Festival", "Embed appearance · Festival",
                         "Registration · Festival", "Review defaults", "My upload defaults")
        for label in family_labels:
            sender.get_by_label("Saved preset").select_option(label=label)
            with sender.expect_download() as downloaded:
                sender.get_by_role("button", name="Download preset").click()
            path = downloaded.value.path()
            content = path.read_bytes()
            assert secret.encode() not in content and b"password_hash" not in content and b'"actor"' not in content
            if label.startswith("Registration"):
                invalid = json.loads(content)
                invalid["assets"]["background_image"]["data"] = base64.b64encode(b"bad bytes").decode()
                receiver.get_by_label("Preset file").set_input_files(
                    {"name": "damaged.json", "mimeType": "application/json", "buffer": json.dumps(invalid).encode()})
                receiver.get_by_role("button", name="Import preset").click()
                expect(receiver.get_by_role("status")).to_contain_text("asset does not match its checksum")
            receiver.get_by_label("Preset file").set_input_files(path)
            expect(receiver.locator("#presetFileSelection")).to_have_text(label)
            if label in ("Review defaults", "My upload defaults"):
                receiver.get_by_label("New password").fill("destination station password")
            receiver.get_by_role("button", name="Import preset").click()
            if label in ("Review defaults", "My upload defaults"):
                expect(receiver.get_by_role("status")).to_contain_text("Approve replacing")
                receiver.get_by_label("Replace existing settings with this preset").check()
                receiver.get_by_role("button", name="Import preset").click()
            expect(receiver.get_by_role("status")).to_have_text(label + " imported.")

        with closing(sqlite3.connect(destination)) as db:
            for table in ("review_defaults", "library_upload_defaults"):
                [password] = db.execute(f"SELECT password_hash FROM {table}").fetchone()
                assert check_password_hash(password, "destination station password")
            assert db.execute("SELECT COUNT(*) FROM video_appearance_preset").fetchone() == (2,)
            [form] = db.execute("SELECT settings FROM viewer_form_preset WHERE name='Festival'").fetchone()
            assert json.loads(form)["appearance"]["background_image"] == digest
            assert db.execute("SELECT content FROM review_logo WHERE digest=?", (digest,)).fetchone() == (image,)
            [upload] = db.execute("SELECT settings FROM library_upload_defaults").fetchone()
            assert "upload_metadata" not in json.loads(upload)
        review = client.get("/api/review-defaults", headers=auth).json
        assert review["auto_create"] and not review["dark"]
        assert client.get("/api/team/presets").status_code == 403
        invite = client.post("/api/team/invitations", headers=auth, json=dict(email="admin@example.test", role="admin"))
        admin = receiver.context.browser.new_page()
        join = admin.request.post(receiver.url.split("/operator", 1)[0] + "/api/team/join",
                                  headers={"X-CuePorch-Team": "1"},
                                  data=dict(invitation=invite.json["path"].split("#", 1)[1],
                                            name="Administrator", password="Administrator fixture password"))
        assert join.status == 201
        admin.goto(receiver.url + "?team=1")
        expect(admin.get_by_label("Saved preset")).to_have_value("")
        expect(admin.get_by_label("Saved preset").locator("option")).to_have_text(["No saved presets"])
        assert admin.request.get(receiver.url.split("/operator", 1)[0] + "/api/team/presets/export?kind=review_defaults",
                                 headers={"Authorization": "Bearer team-session"}).status == 403


def test_portable_presets_keep_settings_and_artwork_without_passwords(tmp_path, monkeypatch):
    collection = tmp_path / "collection"
    (collection / "objects").mkdir(parents=True)
    (collection / "manifest.json").write_text(json.dumps(dict(schema=1, institution="station", works=[])))
    database = tmp_path / "workspace.sqlite"
    monkeypatch.setattr(institution.library_worker, "start", lambda *args: lambda: None)
    app = institution.create_app(collection, database, secrets.token_urlsafe(32), "station")
    with ExitStack() as cleanup:
        for name, stop in app.extensions.items():
            if name.startswith("stop_") and callable(stop):
                cleanup.callback(stop)
        image_file = BytesIO()
        Image.new("RGB", (20, 20), "#164e5a").save(image_file, format="PNG")
        image = image_file.getvalue()
        digest = hashlib.sha256(image).hexdigest()
        marker = "secret-hash-must-not-export"
        watch = dict(theme="dark", logo=digest)
        embed = dict(show_title=False, logo=digest)
        registration = dict(enabled=True, appearance=dict(logo=digest, background_image=digest))
        review = dict(auto_create=True, allow_versions=True, logo=digest)
        upload = dict(visibility="password", embed="domains", domains=["example.test"], download=False)
        with closing(sqlite3.connect(database)) as db, db:
            db.execute("INSERT INTO review_logo VALUES (?,?,?)", (digest, "image/png", image))
            db.executemany("INSERT INTO video_appearance_preset VALUES (?,?,?)",
                           [("watch", "Festival", json.dumps(watch)), ("embed", "Festival", json.dumps(embed))])
            db.execute("INSERT INTO viewer_form_preset VALUES (?,?)", ("Festival", json.dumps(registration)))
            db.execute("INSERT INTO review_defaults VALUES (1,?,?)", (json.dumps(review), marker))
            db.execute("INSERT INTO library_upload_defaults VALUES (?,?,?)", ("team:actor", json.dumps(upload), marker))

        target = tmp_path / "export"
        export(collection, database, target)
        raw = (target / "rights-and-routes.json").read_text(encoding="utf-8")
        rights = json.loads(raw)
        assert rights["video_appearance_preset"] == [
            dict(surface="embed", name="Festival", settings=embed),
            dict(surface="watch", name="Festival", settings=watch),
        ]
        assert rights["viewer_form_preset"] == [dict(name="Festival", settings=registration)]
        assert rights["review_defaults"] == [dict(settings=review, requires_new_password=True)]
        assert rights["library_upload_defaults"] == [
            dict(actor="team:actor", settings=upload, requires_new_password=True),
        ]
        assert marker not in raw and "password_hash" not in raw
        assert list(rights["preset_artwork"]) == [digest]
        artwork = rights["preset_artwork"][digest]
        assert artwork["mime"] == "image/png"
        assert (target / artwork["path"]).read_bytes() == image
        checksums = json.loads((target / "SHA256.json").read_text(encoding="utf-8"))
        assert checksums[artwork["path"]] == digest

        destination = tmp_path / "destination"
        (destination / "objects").mkdir(parents=True)
        (destination / "manifest.json").write_text(json.dumps(dict(schema=1, institution="target", works=[])))
        target_db = tmp_path / "target.sqlite"
        operator = secrets.token_urlsafe(32)
        target_app = institution.create_app(destination, target_db, operator, "target")
        for name, stop in target_app.extensions.items():
            if name.startswith("stop_") and callable(stop):
                cleanup.callback(stop)
        client = target_app.test_client()
        auth = {"Authorization": "Bearer " + operator, "X-CuePorch-Team": "1"}
        endpoint = "/api/team/presets/import"

        def restore(kind, record, **options):
            return client.post(endpoint, headers=auth, json=dict(kind=kind, record=record, **options))

        watch_record = rights["video_appearance_preset"][1]
        assert client.post(endpoint, json=dict(kind="video_appearance_preset", record=watch_record)).status_code == 403
        assert client.post(endpoint, headers=auth | {"Origin": "https://foreign.example"},
                           json=dict(kind="video_appearance_preset", record=watch_record)).status_code == 403
        invite = client.post("/api/team/invitations", headers=auth, json=dict(email="admin@example.test", role="admin"))
        admin = target_app.test_client()
        joined = admin.post("/api/team/join", headers={"X-CuePorch-Team": "1"}, json=dict(
            invitation=invite.json["path"].split("#", 1)[1], name="An administrator", password="Testing presets as admin",
        ))
        assert joined.status_code == 201
        admin_headers = {"Authorization": "Bearer team-session", "X-CuePorch-Team": "1"}
        assert admin.get("/api/review-defaults", headers=admin_headers).status_code == 200
        assert admin.post(endpoint, headers=admin_headers,
                          json=dict(kind="video_appearance_preset", record=watch_record)).status_code == 403
        policy_path = "/api/team/sharing-policy"
        policy = client.get(policy_path, headers=auth).json
        policy["rules"]["admin"]["modes"] = ["private"]
        assert client.put(policy_path, headers=auth, json=policy).status_code == 200
        assert admin.post(endpoint, headers=admin_headers, json=dict(
            kind="library_upload_defaults", record=rights["library_upload_defaults"][0], password="New destination password",
        )).status_code == 403
        assert restore("video_appearance_preset", watch_record).status_code == 400
        logo = client.post("/api/review-logos", headers=auth, data={"logo": (BytesIO(image), "logo.png")})
        assert logo.status_code == 201 and logo.json["logo"] == digest
        for kind in ("video_appearance_preset", "viewer_form_preset"):
            for record in rights[kind]:
                response = restore(kind, record)
                assert response.status_code == 200, response.get_data(as_text=True)
        changed_watch = dict(watch_record, settings=dict(watch, theme="light"))
        assert restore("video_appearance_preset", changed_watch).status_code == 409
        assert restore("video_appearance_preset", watch_record).status_code == 200
        assert restore("video_appearance_preset", changed_watch, replace=True).status_code == 200
        assert restore("video_appearance_preset", watch_record, replace=True).status_code == 200
        for kind in ("review_defaults", "library_upload_defaults"):
            record = rights[kind][0]
            assert restore(kind, record).status_code == 400
            response = restore(kind, record, password="New destination password")
            assert response.status_code == 200, response.get_data(as_text=True)
            assert restore(kind, record, password="Another destination password").status_code == 409
        with closing(sqlite3.connect(target_db)) as db:
            assert db.execute("SELECT actor FROM library_upload_defaults").fetchall() == [("operator",)]
            for table in ("library_upload_defaults", "review_defaults"):
                [digest_or_hash] = db.execute(f"SELECT password_hash FROM {table}").fetchone()
                assert check_password_hash(digest_or_hash, "New destination password")
        assert admin.post(endpoint, headers=admin_headers, json=dict(
            kind="library_upload_defaults",
            record=dict(actor="foreign:identity", settings=dict(visibility="private", embed="disabled"),
                        requires_new_password=False),
        )).status_code == 200
        assert admin.get("/api/library/upload-defaults", headers=admin_headers).json["visibility"] == "private"
        assert client.get("/api/library/upload-defaults", headers=auth).json["visibility"] == "password"

        clip = tmp_path / "clip.mp4"
        converted = run_media([*LOCAL_FFMPEG, "-v", "error", "-f", "lavfi", "-i", "color=s=160x90:r=2:d=1",
                               "-c:v", "libx264", "-threads", "1", str(clip)], timeout=20)
        assert converted.returncode == 0, converted.stderr
        with clip.open("rb") as stream:
            upload_request = client.post("/api/library/uploads", headers=auth, data={
                "file": (stream, "clip.mp4"), "upload_id": secrets.token_hex(16),
            })
        assert upload_request.status_code == 201, upload_request.get_data(as_text=True)
        work_api = "/api/library/work/" + upload_request.json["id"]
        privacy = client.get(work_api + "/privacy", headers=auth).json
        assert privacy["visibility"] == "password" and privacy["has_password"]
        assert privacy["domains"] == ["example.test"]
        [review_link] = client.get(work_api + "/review-links", headers=auth).json
        assert review_link["allow_versions"] and review_link["password"] and review_link["logo"] == digest
        for surface in ("watch", "embed"):
            path = work_api + "/appearance/" + surface
            [preset] = client.get(path, headers=auth).json["presets"]
            assert preset["name"] == "Festival" and preset["settings"]["logo"] == digest
            assert client.put(path, headers=auth, json=preset["settings"]).json["settings"] == preset["settings"]
        path = work_api + "/registration"
        form = client.get(path, headers=auth).json
        preset = form["presets"]["Festival"]
        response = client.put(path, headers=auth, json=dict(revision=form["revision"], settings=preset))
        assert response.status_code == 200 and response.json["settings"]["appearance"]["background_image"] == digest

        with closing(sqlite3.connect(database)) as db, db:
            db.execute("UPDATE review_logo SET content=? WHERE digest=?", (b"corrupt", digest))
        failed = tmp_path / "failed"
        with pytest.raises(ValueError, match="Preset artwork verification failed"):
            export(collection, database, failed)
        assert not failed.exists()


def test_browser_transfers_appearance_presets_with_assets(tmp_path, monkeypatch):
    monkeypatch.setenv("CUEPORCH_PUBLIC_URL", "")
    monkeypatch.setattr(institution.library_worker, "start", lambda *args, **kwargs: None)
    clip = tmp_path / "Station.mp4"
    converted = run_media([*LOCAL_FFMPEG, "-v", "error", "-f", "lavfi", "-i", "color=s=160x90:r=4:d=1",
                           "-c:v", "libx264", "-threads", "1", str(clip)], timeout=20)
    assert converted.returncode == 0, converted.stderr
    stamp = BytesIO()
    Image.new("RGB", (23, 23), "#164e5a").save(stamp, "PNG")
    logo = stamp.getvalue()
    font = FIXTURE_FONT.read_bytes()
    name = "Festival / Evening"
    transfer_path = "/api/team/presets/appearance"

    with ExitStack() as cleanup, sync_playwright() as playwright, chromium(playwright) as browser:
        def installation(label):
            root = tmp_path / label
            (root / "objects").mkdir(parents=True)
            (root / "manifest.json").write_text(json.dumps(dict(schema=1, institution=label, works=[])))
            operator = secrets.token_urlsafe(32)
            auth = {"Authorization": "Bearer " + operator, "X-CuePorch-Team": "1"}
            database = tmp_path / (label + ".sqlite")
            app = institution.create_app(root, database, operator, label)
            for key, stop in app.extensions.items():
                if key.startswith("stop_") and callable(stop):
                    cleanup.callback(stop)
            client = app.test_client()
            with clip.open("rb") as stream:
                upload = client.post("/api/library/uploads", headers=auth, data={
                    "file": (stream, clip.name), "upload_id": secrets.token_hex(16),
                    "privacy": json.dumps({"visibility": "public", "embed": "anywhere"}),
                })
            assert upload.status_code == 201, upload.text
            page = browser.new_page(accept_downloads=True)
            page.add_init_script(f"sessionStorage.setItem('cueporchOperator', {json.dumps(operator)})")
            return page, serve(cleanup, app), upload.json["id"], client, auth, database

        source, source_url, source_work, client, auth, _ = installation("source")
        source.goto(source_url + "/operator/brand-kits")
        source.get_by_role("button", name="New brand kit").click()
        source.get_by_label("Kit name").fill("Transfer branding")
        source.get_by_label("Background", exact=True).fill("#221143")
        source.get_by_label("Custom font").set_input_files(FIXTURE_FONT)
        source.get_by_label("Logo image").set_input_files({"name": "festival.png", "mimeType": "image/png", "buffer": logo})
        source.get_by_role("button", name="Save brand kit").click()
        expect(source.locator("#brandKitStatus")).to_have_text("Brand kit saved.")
        [kit] = client.get("/api/library/brand-kits", headers=auth).json["kits"]
        appearance = f"/operator/videos/{source_work}/appearance"
        source.goto(source_url + appearance)

        def select_surface(surface):
            selector = source.get_by_label("Player surface")
            expect(selector).to_be_visible()
            if selector.input_value() != surface:
                selector.select_option(surface)
            expect(source.get_by_label("Saved preset")).to_be_enabled()

        for surface in ("watch", "embed"):
            select_surface(surface)
            source.get_by_label("Reusable brand kit").select_option(kit["id"])
            source.get_by_role("button", name="Use brand kit").click()
            source.get_by_label("Show video title").check()
            source.get_by_label("Save as a named preset").fill(name)
            source.get_by_role("button", name="Save appearance").click()
            expect(source.get_by_label("Saved preset").locator("option", has_text=name)).to_have_count(1)
        assert client.delete("/api/library/brand-kits/" + kit["id"], headers=auth,
                             json={"revision": kit["revision"]}).status_code == 204
        source.reload()
        packages = {}
        for surface in ("watch", "embed"):
            select_surface(surface)
            source.get_by_label("Saved preset").select_option(name)
            with source.expect_download() as completed:
                source.get_by_role("button", name="Download selected preset").click()
            file = tmp_path / completed.value.suggested_filename
            completed.value.save_as(file)
            package = json.loads(file.read_text())
            assert package["record"]["surface"] == surface
            for field, content in (("logo", logo), ("custom_font", font)):
                asset = package["assets"][field]
                digest = hashlib.sha256(content).hexdigest()
                assert asset["sha256"] == package["record"]["settings"][field] == digest
                assert base64.b64decode(asset["data"]) == content
            packages[surface] = (file, package)

        target, target_url, target_work, target_client, target_auth, target_db = installation("target")
        package = packages["watch"][1]
        assert target_client.post(transfer_path, json=package).status_code == 403
        assert target_client.post(transfer_path, headers=target_auth | {"Origin": "https://elsewhere.test"},
                                  json=package).status_code == 403
        invite = client.post("/api/team/invitations", headers=auth, json=dict(email="admin@example.test", role="admin"))
        admin = client.application.test_client()
        headers = {"Authorization": "Bearer team-session", "X-CuePorch-Team": "1"}
        joined = admin.post("/api/team/join", headers=headers, json=dict(
            invitation=invite.json["path"].split("#", 1)[1], name="An administrator", password="Testing presets as admin",
        ))
        assert joined.status_code == 201
        assert admin.get("/api/library/brand-kits", headers=headers).status_code == 200
        assert admin.get(transfer_path, headers=headers, query_string={"surface": "watch", "name": name}).status_code == 403
        assert admin.post(transfer_path, headers=headers, json=package).status_code == 403
        target.goto(f"{target_url}/operator/videos/{target_work}/appearance")
        choose = target.get_by_label("Appearance preset file")
        submit = target.get_by_role("button", name="Import preset")
        status = target.locator("#appearanceMessage")
        invalid = package | {"assets": package["assets"] | {
            "custom_font": package["assets"]["custom_font"] | {"data": "aW52YWxpZA=="},
        }}
        choose.set_input_files({"name": "tampered.json", "mimeType": "application/json",
                                "buffer": json.dumps(invalid).encode()})
        submit.click()
        expect(status).to_have_text("The preset asset does not match its checksum.")
        with closing(sqlite3.connect(target_db)) as db:
            assert db.execute("SELECT count(*) FROM review_logo").fetchone()[0] == 0
            assert db.execute("SELECT count(*) FROM team_brand_font").fetchone()[0] == 0
        target.get_by_label("Save as a named preset").fill(name)
        target.get_by_role("button", name="Save appearance").click()
        expect(status).to_have_text("Appearance saved.")
        choose.set_input_files(packages["watch"][0])
        target.once("dialog", lambda dialog: dialog.dismiss())
        submit.click()
        expect(status).to_have_text("Preset kept. Import canceled.")
        target.once("dialog", lambda dialog: dialog.accept())
        for surface in ("watch", "embed"):
            if surface == "embed":
                choose.set_input_files(packages[surface][0])
            submit.click()
            expect(status).to_have_text("Preset imported. Save appearance to apply it to this video.")
            expect(target.get_by_label("Player surface")).to_have_value(surface)
            expect(target.get_by_label("Saved preset")).to_have_value(name)
            expect(target.get_by_label("Background", exact=True)).to_have_value("#221143")
            target.get_by_role("button", name="Save appearance").click()
            expect(status).to_have_text("Appearance saved.")
        assert target_client.get("/api/library/brand-kits", headers=target_auth).json["kits"] == []

        viewer = browser.new_page()
        assert viewer.goto(f"{target_url}/watch/work/{target_work}").ok
        embed_url = f"{target_url}/embed/work/{target_work}"
        with viewer.expect_response(embed_url) as loaded:
            viewer.evaluate("""url => {
                const frame = document.createElement("iframe");
                frame.src = url;
                document.body.append(frame);
            }""", embed_url)
        assert loaded.value.ok
        for player, title in ((viewer, "h1"), (viewer.frame_locator("iframe"), ".player-brand span")):
            logo_width = player.get_by_alt_text("Publisher logo").evaluate(
                "async image => { await image.decode(); return image.naturalWidth; }")
            assert logo_width == 23
            ink = player.locator(title).evaluate("""async (node, glyph) => {
                const family = getComputedStyle(node).fontFamily;
                if (!family.startsWith("CuePorchTitle,") || !(await document.fonts.load("48px " + family, glyph)).length) return 0;
                const context = document.createElement("canvas").getContext("2d");
                context.font = "48px " + family;
                context.fillText(glyph, 10, 60);
                return context.getImageData(0, 0, 100, 80).data.filter((value, i) => i % 4 === 3 && value === 255).length;
            }""", PROBE)
            assert ink >= 400
