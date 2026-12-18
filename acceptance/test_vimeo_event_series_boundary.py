"""Verify the operator-inventory Event Series boundary, validation and reporting."""

from contextlib import ExitStack
import csv
import io
import json
import secrets
import sqlite3
from urllib.parse import quote

from institution import create_app


ACCOUNT = "/users/10"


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
                    "account": ACCOUNT}),
        encoding="utf-8",
    )
    manifest = {
        "institution": "station", "schema": 1, "works": [],
        "showcases": [], "channels": [], "groups": [], "folders": [],
        "live_event_archives": [
            {"source_id": source_id, "title": f"Council live {source_id}",
             "issues": [], "recordings": []}
            for source_id in ("801", "802")
        ],
        "source_profile": {"name": "Station"},
    }
    (vimeo / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    (tmp_path / "workspace-vimeo-progress.json").write_text(
        json.dumps({"state": "transferred"}), encoding="utf-8"
    )
    monkeypatch.setenv("CUEPORCH_PUBLIC_URL", "")
    monkeypatch.setenv("CUEPORCH_PEERTUBE_ORIGIN", "")
    monkeypatch.setattr("institution.library_worker.start", lambda *args, **kwargs: None)
    app = create_app(home, database, operator, "station")
    return app, database, operator, {"Authorization": f"Bearer {operator}"}


def add_event_mapping(database, source_id):
    uid = f"event-{source_id}"
    with sqlite3.connect(database) as con:
        con.execute("INSERT INTO live_event VALUES(?,?,?,?,NULL,?)",
                    (uid, f"event-{source_id}", "revision", "{}", "2026-12-18"))
        con.execute("INSERT INTO vimeo_live_event_cutover VALUES(?,?,?)",
                    (ACCOUNT, source_id, uid))
    return uid


def inventory(series):
    return {"version": 1, "account": ACCOUNT, "series": series}


def entry(source_id, *, title="Council program", event_ids=("801",), complete=True, **extra):
    return {"source_id": source_id, "title": title, "event_ids": list(event_ids),
            "membership_complete": complete} | extra


def test_event_series_inventory_validation_messages(tmp_path, monkeypatch):
    app, database, operator, auth = build_workspace(tmp_path, monkeypatch)
    with ExitStack() as cleanup:
        for name, stop in app.extensions.items():
            if name.startswith("stop_") and callable(stop):
                cleanup.callback(stop)
        client = app.test_client()
        intake = "/api/migration/event-series"
        good = inventory([entry("series-one")])

        assert client.post(intake, json=good).status_code == 403
        malformed = client.post(intake, headers=auth, data="{", content_type="application/json")
        assert malformed.status_code == 422
        assert "version 1 Vimeo Event Series inventory" in malformed.get_data(as_text=True)
        assert "JSON object" in client.post(intake, headers=auth, json=[]).get_data(as_text=True)
        assert "account, series" in client.post(
            intake, headers=auth, json={"version": 1}).get_data(as_text=True)
        assert "Unsupported Event Series inventory fields: extra" in client.post(
            intake, headers=auth, json=good | {"extra": True}).get_data(as_text=True)
        assert "version 1" in client.post(
            intake, headers=auth, json=good | {"version": 2}).get_data(as_text=True)
        assert "another Vimeo account" in client.post(
            intake, headers=auth, json=good | {"account": "/users/12"}).get_data(as_text=True)
        assert "list of one to 100" in client.post(
            intake, headers=auth, json=good | {"series": "bad"}).get_data(as_text=True)
        assert "List one to 100" in client.post(
            intake, headers=auth, json=good | {"series": []}).get_data(as_text=True)
        assert "JSON object" in client.post(
            intake, headers=auth, json=good | {"series": ["bad"]}).get_data(as_text=True)
        assert "Unsupported Event Series fields: extra" in client.post(
            intake, headers=auth,
            json=inventory([entry("series-one", extra=True)])).get_data(as_text=True)
        missing = client.post(intake, headers=auth,
                              json=inventory([{"source_id": "series-one", "title": "Title",
                                               "event_ids": ["801"]}]))
        assert "membership_complete" in missing.get_data(as_text=True)
        assert "source_id" in client.post(
            intake, headers=auth, json=inventory([entry("bad id")])).get_data(as_text=True)
        assert "listed more than once" in client.post(
            intake, headers=auth,
            json=inventory([entry("series-one"), entry("series-one")])).get_data(as_text=True)
        assert "true or false" in client.post(
            intake, headers=auth,
            json=inventory([entry("series-one", complete="yes")])).get_data(as_text=True)
        assert "JSON array" in client.post(
            intake, headers=auth,
            json=inventory([entry("series-one") | {"event_ids": "801"}])).get_data(as_text=True)
        too_many = client.post(
            intake, headers=auth,
            json=inventory([entry("series-one", event_ids=[str(i) for i in range(101)])]))
        assert "up to 100" in too_many.get_data(as_text=True)
        assert "numeric strings" in client.post(
            intake, headers=auth,
            json=inventory([entry("series-one", event_ids=["abc"])])).get_data(as_text=True)
        assert "remove duplicates" in client.post(
            intake, headers=auth,
            json=inventory([entry("series-one", event_ids=["801", "801"])])).get_data(as_text=True)
        assert client.post(intake, headers=auth,
                           json=inventory([entry("series-one", title=" ")] )).status_code == 422
        long_description = client.post(
            intake, headers=auth,
            json=inventory([entry("series-one", description="x" * 5001)]))
        assert long_description.status_code == 422

        status = client.get("/api/migration", headers=auth).get_json()
        assert status["event_series"] == []


def test_event_series_boundary_states_reports_and_local_edits(tmp_path, monkeypatch):
    app, database, operator, auth = build_workspace(tmp_path, monkeypatch)
    with ExitStack() as cleanup:
        for name, stop in app.extensions.items():
            if name.startswith("stop_") and callable(stop):
                cleanup.callback(stop)
        client = app.test_client()
        intake = "/api/migration/event-series"
        pending_doc = entry("source-pending", event_ids=["801", "802"])
        incomplete_doc = entry("source-incomplete", title="Incomplete program",
                               event_ids=["801"], complete=False)
        mapped_doc = entry("source-mapped", title="Mapped program", event_ids=["801"])
        document = inventory([pending_doc, incomplete_doc, mapped_doc])

        response = client.post(intake, headers=auth, json=document)
        assert response.status_code == 200, response.get_data(as_text=True)
        initial = {item["source_id"]: item for item in response.get_json()["series"]}
        assert initial["source-pending"]["state"] == "event mappings needed"
        assert initial["source-pending"]["missing"] == ["801", "802"]
        assert "Map the remaining listed Vimeo events" in initial["source-pending"]["detail"]
        assert initial["source-incomplete"]["state"] == "source membership incomplete"
        assert "will not create a partial series" in initial["source-incomplete"]["detail"]
        assert initial["source-mapped"]["state"] == "event mappings needed"
        assert initial["source-mapped"]["missing"] == ["801"]

        status = client.get("/api/migration", headers=auth).get_json()
        status_series = {item["source_id"]: item for item in status["event_series"]}
        assert "Map the remaining listed Vimeo events" in status_series["source-pending"]["detail"]
        assert status["disposition_summary"]["resources"]["event series"]["reconstructed"] == 2
        assert status["disposition_summary"]["resources"]["event series"]["unavailable"] == 1

        resources = client.get("/api/migration/resources.csv", headers=auth)
        rows = list(csv.DictReader(io.StringIO(resources.get_data(as_text=True))))
        series_rows = {row["source_id"]: row for row in rows if row["resource"] == "event series"}
        assert series_rows["source-pending"]["state"] == "event mappings needed"
        assert "Map the remaining listed Vimeo events" in series_rows["source-pending"]["detail"]
        assert "Unmapped Vimeo event IDs: 801, 802" in series_rows["source-pending"]["detail"]
        assert "will not create a partial series" in series_rows["source-incomplete"]["detail"]

        report = client.get("/api/migration/dispositions.json?resource=event%20series",
                            headers=auth).get_json()
        by_id = {row["source_id"]: row for row in report["rows"]}
        assert by_id["source-pending"]["category"] == "reconstructed"
        assert by_id["source-incomplete"]["category"] == "unavailable"
        assert by_id["source-mapped"]["category"] == "reconstructed"
        assert by_id["source-pending"]["source_uri"] == "/event_series/source-pending"

        event801 = add_event_mapping(database, "801")
        event802 = add_event_mapping(database, "802")
        response = client.post(intake, headers=auth, json=document)
        assert response.status_code == 200, response.get_data(as_text=True)
        created = {item["source_id"]: item for item in response.get_json()["series"]}
        assert created["source-pending"]["state"] == "mapped"
        assert created["source-pending"]["missing"] == []
        assert created["source-pending"]["target"]
        assert created["source-mapped"]["state"] == "mapped"
        assert created["source-mapped"]["target"]
        assert created["source-incomplete"]["state"] == "source membership incomplete"
        assert created["source-incomplete"]["target"] is None
        with sqlite3.connect(database) as con:
            page_count = con.execute("SELECT COUNT(*) FROM live_series_page").fetchone()[0]
            settings = json.loads(con.execute(
                "SELECT settings FROM live_series_page WHERE id=?",
                (created["source-pending"]["target"],)).fetchone()[0])
        assert page_count == 2
        assert settings["visibility"] == "private"
        assert settings["events"] == [event801, event802]
        assert settings["title"] == "Council program"

        downgrade = inventory([pending_doc | {"event_ids": [], "membership_complete": False}])
        preserved = client.post(intake, headers=auth, json=downgrade).get_json()["series"]
        preserved_pending = next(item for item in preserved if item["source_id"] == "source-pending")
        assert preserved_pending["state"] == "mapped"
        assert preserved_pending["event_count"] == 2

        pending_target = created["source-pending"]["target"]
        with sqlite3.connect(database) as con:
            settings = json.loads(con.execute(
                "SELECT settings FROM live_series_page WHERE id=?", (pending_target,)).fetchone()[0])
            settings["title"] = "Locally edited series"
            con.execute("UPDATE live_series_page SET settings=? WHERE id=?",
                        (json.dumps(settings), pending_target))
        differs = client.post(intake, headers=auth, json=document).get_json()["series"]
        differs_pending = next(item for item in differs if item["source_id"] == "source-pending")
        assert differs_pending["state"] == "destination differs"
        assert differs_pending["target"] == pending_target
        assert "Local edits are preserved" in differs_pending["detail"]

        mapped_target = created["source-mapped"]["target"]
        with sqlite3.connect(database) as con:
            con.execute("DELETE FROM live_series_page WHERE id=?", (mapped_target,))
        removed = client.post(intake, headers=auth, json=document).get_json()["series"]
        removed_mapped = next(item for item in removed if item["source_id"] == "source-mapped")
        assert removed_mapped["state"] == "removed locally"
        assert removed_mapped["target"] is None
        assert "deleted locally" in removed_mapped["detail"]

        manual = client.post(
            f"/api/migration/dispositions/{quote('event series', safe='')}/source-pending",
            headers=auth,
            json={"disposition": "not migrating", "note": "Keep the old Vimeo series."},
        )
        assert manual.status_code == 200, manual.get_data(as_text=True)
        assert manual.get_json()["source_uri"] == "/event_series/source-pending"
        report = client.get("/api/migration/dispositions.json?resource=event%20series",
                            headers=auth).get_json()
        by_id = {row["source_id"]: row for row in report["rows"]}
        assert by_id["source-pending"]["state"] == "destination differs"
        assert by_id["source-pending"]["category"] == "unavailable"
        assert by_id["source-pending"]["manual_disposition"] == (
            "not migrating: Keep the old Vimeo series."
        )
        assert by_id["source-mapped"]["category"] == "unavailable"
        assert by_id["source-incomplete"]["category"] == "unavailable"
