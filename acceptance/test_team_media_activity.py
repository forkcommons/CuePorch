"""Workspace operator report exposes governance outcomes without action payloads."""
import csv
import json
import sqlite3
import time
from contextlib import ExitStack, closing
from io import StringIO

from institution import create_app
from installed_versions import generate_replacement


def test_media_activity_export_time_window_privacy_and_redaction(tmp_path):
    key = "synthetic-test-operator-credential"
    db = tmp_path / "institution.sqlite"
    (tmp_path / "manifest.json").write_text(json.dumps(dict(institution="Station", schema=1, works=[])))
    app = create_app(tmp_path, db, key, "Station")
    with ExitStack() as cleanup:
        for name, stop in app.extensions.items():
            if name.startswith("stop_") and callable(stop):
                cleanup.callback(stop)
        now = time.time()
        with closing(sqlite3.connect(db)) as con, con:
            con.executemany("INSERT INTO action VALUES(?,?,?,?,?,?,?)", [
                ("recent", "publication", json.dumps({"work": "=unsafe", "token": "never-export"}), "waiting", None, None, now),
                ("older", "caption", "{}", "eligible", "automatic", None, now - 31 * 86400),
            ])
        client = app.test_client()
        path = "/api/team/media-activity.csv"
        assert client.get(path).status_code in (401, 403)
        response = client.get(path, headers={"Authorization": "Bearer " + key})
        assert response.status_code == 200
        assert response.cache_control.no_store
        body = response.get_data(as_text=True)
        assert "never-export" not in body and "older" not in body
        rows = list(csv.DictReader(StringIO(body)))
        assert len(rows) == 1
        assert rows[0]["Video or event ID"] == "'=unsafe"
        assert rows[0]["Status"] == "waiting" and rows[0]["Action ID"] == "recent"


def test_media_activity_uses_successful_mutations_and_keeps_access_secrets_private(tmp_path):
    key = "synthetic-actor-key-for-media-audit"
    work_password = "private screening passphrase"
    review_password = "private review passphrase"
    (tmp_path / "objects").mkdir()
    (tmp_path / "manifest.json").write_text(json.dumps(dict(institution="Station", schema=1, works=[])))
    app = create_app(tmp_path, tmp_path / "institution.sqlite", key, "Station")
    with ExitStack() as cleanup:
        for name, stop in app.extensions.items():
            if name.startswith("stop_") and callable(stop):
                cleanup.callback(stop)
        client = app.test_client()
        auth = {"Authorization": "Bearer " + key}
        asset = generate_replacement(tmp_path / "source.mp4", width=160)
        folder_data = {"name": "Media audit folder", "color": "#336699"}
        folder = client.post("/api/library/folders", headers=auth, json=folder_data)
        assert folder.status_code == 201
        folder_id = folder.json["id"]
        folder_path = "/api/library/folders/" + folder_id
        assert client.put(folder_path, headers=auth, json=folder_data).status_code == 200
        assert client.put(folder_path, headers=auth, json=folder_data | {"color": "#55aa55"}).status_code == 200

        def upload():
            with asset.open("rb") as file:
                return client.post("/api/library/uploads", headers=auth,
                                   data={"file": (file, "source.mp4"), "upload_id": "1912407b0f1c4cb8ba552cad009f4b58"})

        created = upload()
        assert created.status_code == 201, created.get_data(as_text=True)
        uid = created.json["id"]
        assert upload().status_code == 200
        move = {"works": [uid], "folder": folder_id}
        assert client.put("/api/library/placement", headers=auth, json=move).status_code == 204
        assert client.put("/api/library/placement", headers=auth, json=move).status_code == 204
        review = client.post("/api/library/work/" + uid + "/review-links", headers=auth,
                             json={"name": "Review fixture", "password": review_password})
        assert review.status_code == 201, review.get_data(as_text=True)
        privacy = client.put("/api/library/work/" + uid + "/privacy", headers=auth,
                             json={"visibility": "password", "embed": "disabled", "password": work_password})
        assert privacy.status_code == 200, privacy.get_data(as_text=True)
        assert client.post("/api/library/recently-deleted", headers=auth,
                           json={"kind": "work", "items": [uid]}).status_code == 202
        assert client.post("/api/library/recently-deleted", headers=auth,
                           json={"kind": "work", "items": [uid]}).status_code == 404

        response = client.get("/api/team/media-activity.csv", headers=auth)
        assert response.status_code == 200 and response.cache_control.no_store
        body = response.get_data(as_text=True)
        assert all(marker not in body for marker in (key, work_password, review_password, review.json["id"]))
        rows = [row for row in csv.DictReader(StringIO(body)) if row["Actor"]]
        assert len(rows) == 7
        operations = {row["Operation"]: (row["Actor"], row["Video or event ID"], row["Status"]) for row in rows}
        assert operations == {
            "folder_created": ("operator", folder_id, "recorded"),
            "folder_changed": ("operator", folder_id, "recorded"),
            "video_uploaded": ("operator", uid, "recorded"),
            "video_moved": ("operator", uid, "recorded"),
            "review_link_created": ("operator", uid, "recorded"),
            "video_privacy_requested": ("operator", uid, "requested"),
            "video_removal_requested": ("operator", uid, "requested"),
        }
        assert client.get("/api/team/media-activity.csv").status_code == 403
