"""Exercise portable Vimeo event restoration."""
from contextlib import ExitStack, closing
import json
import secrets
import sqlite3

import pytest

from filelock import FileLock
import desktop_service
from export_institution import export
from cueporch import dump
from institution import create_app
from library_events import edit
from portable_live_bindings import restore


def test_migrated_live_series_portable_roundtrip(tmp_path, monkeypatch):
    monkeypatch.setattr("institution.library_worker.start", lambda *_: lambda: None)
    operator = secrets.token_urlsafe(32)
    auth = {"Authorization": "Bearer " + operator}
    conflict = tmp_path / "conflict.sqlite"
    source_home, destination_home = tmp_path / "source", tmp_path / "destination"
    destination_home.mkdir()
    original, destination = source_home / "institution.sqlite", destination_home / "institution.sqlite"
    root = source_home / "collection"
    (root / "objects").mkdir(parents=True)
    dump(root / "manifest.json", dict(schema=1, institution="station", works=[]))
    account, event, series = "/users/10", "a" * 32, "b" * 32
    settings = edit(dict(title="Edited event", type="live", visibility="public", latency="standard",
                         save_replay=True, schedule=dict(timezone="UTC", repeat="days", interval=1, count=2,
                         start="2026-11-15T15:00", end="2026-11-15T16:00")))
    with ExitStack() as cleanup:
        def start(db):
            app = create_app(root, db, operator, "station")
            for name, stop in app.extensions.items():
                if name.startswith("stop_") and callable(stop):
                    cleanup.callback(stop)
            return app

        start(original)
        with closing(sqlite3.connect(original)) as db, db:
            db.execute("INSERT INTO live_event VALUES(?,?,?,?,?,?)",
                       (event, "local-event", "rev", json.dumps(settings), "old-approval", "2026-11-15"))
            db.execute("INSERT INTO vimeo_live_event_cutover VALUES(?,?,?)", (account, "801", event))
            db.execute("INSERT INTO live_event_access VALUES(?,?,?)", (event, "secret-marker", "secret-marker"))
            local = dict(title="Edited series", description="", upcoming_mode="grouped", events=[event], visibility="public")
            db.execute("INSERT INTO live_series_page VALUES(?,?,?,?,?,?)",
                       (series, "local-series", "rev", json.dumps(local), "old-approval", "2026-11-15"))
            for source, uid, complete in (("mapped", series, True), ("pending", None, False)):
                definition = dict(title="Source title", description=None, event_ids=["801"], membership_complete=complete)
                db.execute("INSERT INTO vimeo_event_series_cutover VALUES(?,?,?,?)",
                           (account, source, json.dumps(definition), uid))
        archive = tmp_path / "portable"
        monkeypatch.setattr("sys.argv", ["cueporch-service", "--data", str(source_home), "--export-archive", str(archive)])
        with FileLock(source_home / desktop_service.LOCK_FILE), pytest.raises(SystemExit):
            desktop_service.main()
        assert not archive.exists()
        desktop_service.main()
        rights = archive / "rights-and-routes.json"
        raw = rights.read_text(encoding="utf8")
        assert "secret-marker" not in raw and "old-approval" not in raw

        client = start(destination).test_client()
        rights.write_text(raw + " ", encoding="utf8")
        with pytest.raises(ValueError, match="checksum"):
            restore(archive, destination)
        assert not client.get("/api/live-events", headers=auth).json["events"]
        rights.write_text(raw, encoding="utf8")
        collided = start(conflict).test_client()
        with closing(sqlite3.connect(conflict)) as db, db:
            db.execute("INSERT INTO live_series_page VALUES(?,?,?,?,NULL,?)",
                       ("c" * 32, "local-series", "rev", json.dumps(local), "2026-11-15"))
        with pytest.raises(ValueError, match="conflicts"):
            restore(archive, conflict)
        assert not collided.get("/api/live-events", headers=auth).json["events"]

        with closing(sqlite3.connect(conflict)) as db, db:
            db.execute("DELETE FROM live_series_page")
            db.execute("INSERT INTO live_deleted_event VALUES(?,?)", ("d" * 32, "local-event"))
        with pytest.raises(ValueError, match="retired"):
            restore(archive, conflict)
        assert not collided.get("/api/live-events", headers=auth).json["events"]

        monkeypatch.setattr("sys.argv", ["cueporch-service", "--data", str(destination_home),
                                          "--restore-live-bindings", str(archive)])
        desktop_service.main()
        saved = client.get(f"/api/live-events/{event}", headers=auth).json["event"]
        assert saved["title"] == "Edited event"
        assert saved["schedule"] == settings["schedule"]
        assert saved["visibility"] == "private"
        assert client.get("/event-series/local-series").status_code == 404
        with closing(sqlite3.connect(destination)) as db, db:
            assert not db.execute("SELECT 1 FROM live_event_access").fetchone()
            series_settings = json.loads(db.execute("SELECT settings FROM live_series_page").fetchone()[0])
            assert series_settings["events"] == [event] and series_settings["visibility"] == "private"
            db.execute("UPDATE live_series_page SET settings=json_set(settings,'$.title','Destination edit')")
        assert restore(archive, destination) == dict(events=0, series=0, pending_or_removed=0, omitted_local_events=0)
        exported_again = tmp_path / "portable-again"
        export(root, destination, exported_again)
        bindings = json.loads((exported_again / rights.name).read_text())["vimeo_live_bindings"]
        assert [(row["source_id"], row["id"]) for row in bindings["series"]] == [
            ("mapped", series), ("pending", None),
        ]
        assert bindings["series"][0]["settings"]["title"] == "Destination edit"
