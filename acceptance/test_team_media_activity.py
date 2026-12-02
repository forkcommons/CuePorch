"""Workspace operator report exposes governance outcomes without action payloads."""
import csv
import json
import sqlite3
import time
from contextlib import ExitStack, closing
from io import StringIO

from institution import create_app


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
