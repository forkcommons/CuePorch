"""Verify per-resource Vimeo cutover dispositions and the disposition report."""

from contextlib import ExitStack
import csv
import io
import json
from pathlib import Path
import secrets
import sqlite3
from urllib.parse import quote

from institution import create_app
import vimeo_cutover_disposition as dispositions


def test_disposition_resources_and_categories_cover_cutover_classes():
    assert len(dispositions.RESOURCES) == len(set(dispositions.RESOURCES))
    for resource in ("folder", "video", "video version", "version audio track", "version text track",
                     "chapter", "review link", "analytics", "showcase", "channel", "workspace branding",
                     "form", "public catalog link", "live event", "event registration", "event registrants",
                     "event recording", "event replay", "group", "event series", "collaborator"):
        assert resource in dispositions.RESOURCES
    assert dispositions.CATEGORIES == ("migrated", "owner-export", "reconstructed", "unavailable")
    assert dispositions.category("video", "local playback ready") == "migrated"
    assert dispositions.category("video", "owner file needed") == "owner-export"
    assert dispositions.category("group", "requires private draft") == "reconstructed"
    assert dispositions.category("event series", "mapped") == "reconstructed"
    assert dispositions.category("event series", "mapped", manual={"disposition": "not migrating", "note": "x"}) == "unavailable"
    assert dispositions.category("folder", "unmapped") == "unavailable"
    assert dispositions.category("video", "held or withdrawn") == "unavailable"
    assert dispositions.category("form", "owner export needed") == "owner-export"
    assert dispositions.category("public catalog link", "ready") == "reconstructed"
    assert dispositions.category("public catalog link", "existing") == "migrated"
    summary = dispositions.summarize([
        dict(resource="video", category="migrated", manual_disposition=""),
        dict(resource="video", category="owner-export", manual_disposition="owner input needed: x"),
    ])
    assert summary["total"] == 2 and summary["manual"] == 1
    assert summary["categories"]["migrated"] == 1 and summary["categories"]["owner-export"] == 1
    assert summary["resources"]["video"]["owner-export"] == 1


def group(source_id, title, complete):
    return {
        "id": f"vimeo-group-{source_id}",
        "uri": f"/groups/{source_id}",
        "source_id": source_id,
        "title": title,
        "source_visibility": "public",
        "source_privacy": {"view": "anybody", "join": "invite"},
        "source_member_count": 12,
        "source_video_count": 3,
        "source_members": [],
        "members": [],
        "missing": [],
        "membership_complete": complete,
        "issues": [] if complete else ["Vimeo returned HTTP 403 while reading group videos."],
    }


def build_workspace(tmp_path, monkeypatch):
    home = tmp_path / "collection"
    (home / "objects").mkdir(parents=True)
    (home / "manifest.json").write_text(
        json.dumps({"institution": "station", "schema": 1, "works": []}), encoding="utf-8"
    )
    database = tmp_path / "workspace.sqlite"
    operator = secrets.token_urlsafe(32)
    vimeo = tmp_path / "workspace-vimeo"
    vimeo.mkdir()
    (vimeo / "migration.json").write_text(
        json.dumps({"institution": "station", "source": "https://api.vimeo.com",
                    "account": "/users/10"}),
        encoding="utf-8",
    )
    work = {
        "id": "vimeo-71", "provider": "vimeo", "source_id": "71", "title": "Opening night",
        "disposition": "transferred", "source_privacy": "public",
        "chapters": [{"uri": "/videos/71/chapters/1", "title": "Welcome", "timecode": 0}],
        "source_review": {
            "state": "ok",
            "links": [{"id": "501", "name": "Client review", "enabled": True,
                       "expires": None, "source_position": 1}],
            "issues": [],
        },
        "version_recovery": [{
            "uri": "/videos/71/versions/9", "number": 9, "state": "owner_file_needed",
            "issue": "Owner file needed",
            "text_tracks": [{"uri": "/videos/71/versions/9/texttracks/1", "language": "en",
                             "kind": "captions", "state": "recovered"}],
        }],
        "audio_recovery": [{"uri": "/videos/71/versions/9/audio/1", "language": "es",
                            "kind": "alternate", "state": "owner_file_needed",
                            "issue": "Owner file needed"}],
    }
    manifest = {
        "institution": "station", "schema": 1, "works": [work],
        "showcases": [{
            "source_id": "805", "uri": "/users/10/albums/805", "title": "Festival gallery",
            "members": [], "source_members": ["71"], "missing": [], "membership_complete": True,
            "issues": [],
        }],
        "channels": [],
        "groups": [group("601", "Local Filmmakers", True), group("602", "Closed Workshop", False)],
        "folders": [{"id": "vimeo-folder-301", "source_uri": "/users/10/projects/301",
                     "path": "Archive", "name": "Archive"}],
        "live_event_archives": [{
            "source_id": "801", "title": "Council live", "issues": [],
            "recordings": [{"source_id": "71", "title": "Council replay", "work": None}],
            "registration_required": True, "registration_form": True,
        }],
        "source_profile": {"name": "Station"},
    }
    (vimeo / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    (tmp_path / "workspace-vimeo-progress.json").write_text(json.dumps({"state": "transferred"}), encoding="utf-8")
    monkeypatch.setenv("CUEPORCH_PUBLIC_URL", "")
    monkeypatch.setenv("CUEPORCH_PEERTUBE_ORIGIN", "")
    monkeypatch.setattr("institution.library_worker.start", lambda *args, **kwargs: None)
    app = create_app(home, database, operator, "station")
    return app, database, operator, {"Authorization": f"Bearer {operator}"}


def test_disposition_crud_report_and_filters(tmp_path, monkeypatch):
    app, database, operator, auth = build_workspace(tmp_path, monkeypatch)
    with ExitStack() as cleanup:
        for name, stop in app.extensions.items():
            if name.startswith("stop_") and callable(stop):
                cleanup.callback(stop)
        client = app.test_client()
        denied = client.post("/api/migration/dispositions/video/71", json={"disposition": "not migrating", "note": "x"})
        assert denied.status_code == 403

        preview = client.get("/api/migration", headers=auth)
        assert preview.status_code == 200, preview.get_data(as_text=True)
        data = preview.get_json()
        assert data["state"] == "transferred"
        summary = data["disposition_summary"]
        assert summary["total"] > 0
        assert set(summary["categories"]) == set(dispositions.CATEGORIES)
        assert sum(summary["categories"].values()) == summary["total"]

        for resource, source_id, disposition, note in (
            ("video", "71", "owner input needed", "Owner must confirm the opening credits."),
            ("chapter", "/videos/71/chapters/1", "manual recreation", "Recreate chapter markers by hand."),
            ("event registration", "801", "owner input needed", "Owner will supply the event form."),
            ("analytics", "10", "not migrating", "Old analytics stay on Vimeo."),
            ("group", "601", "owner input needed", "Owner will recreate the group."),
        ):
            response = client.post(
                f"/api/migration/dispositions/{resource}/{quote(source_id.lstrip('/'), safe='')}",
                headers=auth, json={"disposition": disposition, "note": note})
            assert response.status_code == 200, (resource, source_id, response.get_data(as_text=True))
            record = response.get_json()
            assert record["resource"] == resource and record["source_id"] == source_id
            assert record["source_uri"]

        folder_response = client.post(
            "/api/migration/dispositions/folder", headers=auth,
            json={"source_id": "/users/10/projects/301", "disposition": "not migrating",
                  "note": "Keep the old archive on Vimeo."})
        assert folder_response.status_code == 200, folder_response.get_data(as_text=True)
        assert folder_response.get_json()["source_id"] == "/users/10/projects/301"
        assert folder_response.get_json()["source_uri"] == "/users/10/projects/301"

        with sqlite3.connect(database) as con:
            con.execute(
                "INSERT INTO vimeo_event_series_cutover(account,source_id,definition) VALUES(?,?,?)",
                ("/users/10", "source-year-2030",
                 json.dumps({"title": "Council program", "description": "",
                             "event_ids": ["801"], "membership_complete": True})),
            )
        response = client.post("/api/migration/dispositions/event series/source-year-2030",
                               headers=auth, json={"disposition": "manual recreation", "note": "Rebuild by hand."})
        assert response.status_code == 200, response.get_data(as_text=True)
        assert response.get_json()["source_uri"] == "/event_series/source-year-2030"

        assert client.post("/api/migration/dispositions/portfolio/71", headers=auth,
                           json={"disposition": "not migrating", "note": "x"}).status_code == 404
        assert client.post("/api/migration/dispositions/video/999", headers=auth,
                           json={"disposition": "not migrating", "note": "x"}).status_code == 404
        assert client.post("/api/migration/dispositions/video/71", headers=auth,
                           json={"disposition": "transferred", "note": "x"}).status_code == 422
        assert client.post("/api/migration/dispositions/video/71", headers=auth,
                           json={"disposition": "not migrating", "note": " "}).status_code == 422
        assert client.post("/api/migration/dispositions/video/bad id", headers=auth,
                           json={"disposition": "not migrating", "note": "x"}).status_code == 422
        assert client.post("/api/migration/dispositions/video/..", headers=auth,
                           json={"disposition": "not migrating", "note": "x"}).status_code == 422

        resources_csv = client.get("/api/migration/resources.csv", headers=auth)
        assert resources_csv.status_code == 200
        resource_rows = list(csv.DictReader(io.StringIO(resources_csv.get_data(as_text=True))))
        video_row = next(row for row in resource_rows if row["resource"] == "video")
        assert video_row["manual_disposition"] == "owner input needed: Owner must confirm the opening credits."
        folder_row = next(row for row in resource_rows if row["resource"] == "folder")
        assert folder_row["manual_disposition"] == "not migrating: Keep the old archive on Vimeo."

        report_json = client.get("/api/migration/dispositions.json", headers=auth)
        assert report_json.status_code == 200
        report = report_json.get_json()
        assert report["filters"] == {"resource": None, "category": None}
        assert report["summary"]["manual"] == len([
            row for row in report["rows"] if row["manual_disposition"]
        ])
        assert report["summary"]["total"] == len(report["rows"])
        resource_names = {row["resource"] for row in report["rows"]}
        for expected in ("video", "folder", "showcase", "showcase video", "group", "chapter",
                         "video version", "version text track", "version audio track", "review link",
                         "public catalog link", "workspace branding", "analytics", "collaborator",
                         "form", "live event", "event registration", "event registrants",
                         "event recording", "event replay", "event series"):
            assert expected in resource_names, expected
        for row in report["rows"]:
            assert row["category"] in dispositions.CATEGORIES
            assert row["source_uri"] or row["resource"] in (
                "event registration", "event registrants", "event recording", "event replay", "video version",
                "version text track", "version audio track", "review link", "chapter", "form",
                "registration history", "showcase video", "channel video",
            ) or row["source_id"] == ""

        csv_report = client.get("/api/migration/dispositions.csv", headers=auth)
        assert csv_report.status_code == 200
        assert "attachment; filename=\"cueporch-vimeo-disposition-report.csv\"" in csv_report.headers["Content-Disposition"]
        assert "private" in csv_report.headers["Cache-Control"]
        rows = list(csv.DictReader(io.StringIO(csv_report.get_data(as_text=True))))
        assert len(rows) == len(report["rows"])
        assert set(rows[0]) == {"resource", "source_id", "title", "source_uri", "destination_id",
                                "state", "category", "manual_disposition", "detail"}
        video_report = next(row for row in rows if row["resource"] == "video")
        assert video_report["category"] == "owner-export"
        assert video_report["manual_disposition"] == "owner input needed: Owner must confirm the opening credits."

        filtered_resource = client.get("/api/migration/dispositions.json?resource=folder", headers=auth).get_json()
        assert filtered_resource["rows"] and all(row["resource"] == "folder" for row in filtered_resource["rows"])
        assert filtered_resource["summary"]["total"] == len(filtered_resource["rows"])
        filtered_category = client.get("/api/migration/dispositions.json?category=reconstructed", headers=auth).get_json()
        assert filtered_category["rows"] and all(row["category"] == "reconstructed" for row in filtered_category["rows"])
        assert all(filtered_category["rows"][i]["resource"] != "analytics" for i in range(len(filtered_category["rows"])))
        assert client.get("/api/migration/dispositions.csv?category=unknown", headers=auth).status_code == 422
        assert client.get("/api/migration/dispositions.csv?resource=portfolio", headers=auth).status_code == 422

        cleared = client.delete("/api/migration/dispositions/video/71", headers=auth)
        assert cleared.status_code == 200 and cleared.get_json()["cleared"] is True
        after = client.get("/api/migration/dispositions.json?resource=video", headers=auth).get_json()
        video_after = next(row for row in after["rows"] if row["source_id"] == "71")
        assert video_after["manual_disposition"] == ""
        assert video_after["category"] != "owner-export"

        with sqlite3.connect(database) as con:
            count = con.execute("SELECT COUNT(*) FROM vimeo_cutover_disposition WHERE account='/users/10'").fetchone()[0]
        assert count == 6
