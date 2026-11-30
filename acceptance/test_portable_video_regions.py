import json
import secrets
import sqlite3
from contextlib import ExitStack, closing

import pytest

import institution
from export_institution import export


def test_export_keeps_video_rights_and_refuses_corrupt_policy(tmp_path, monkeypatch):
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
        policies = [
            {"work": "a", "policy": {"mode": "allow", "areas": ["US-CO | Longmont", "00501"]}},
            {"work": "b", "policy": {"mode": "deny", "areas": ["CA-ON"]}},
        ]
        with closing(sqlite3.connect(database)) as db, db:
            db.executemany("INSERT INTO library_regional_availability VALUES (?,?)",
                           [(item["work"], json.dumps(item["policy"])) for item in reversed(policies)])
        destination = tmp_path / "export"
        export(collection, database, destination)
        records = json.loads((destination / "rights-and-routes.json").read_text())
        assert records["library_regional_availability"] == policies
        with closing(sqlite3.connect(database)) as db, db:
            db.execute("UPDATE library_regional_availability SET policy='invalid' WHERE work='a'")
        failed = tmp_path / "failed-export"
        with pytest.raises(ValueError):
            export(collection, database, failed)
        assert not failed.exists()
