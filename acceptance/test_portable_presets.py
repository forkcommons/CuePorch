import hashlib
import json
import secrets
import sqlite3
from contextlib import ExitStack, closing
from io import BytesIO

import pytest
from PIL import Image
from werkzeug.security import check_password_hash

import institution
from export_institution import export
from media_tools import LOCAL_FFMPEG, run_media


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
