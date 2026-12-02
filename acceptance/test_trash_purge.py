"""A trash purge is irreversible through library routes and preserves public-record safeguards."""
import json
import sqlite3
import time
from contextlib import ExitStack, closing

from filelock import FileLock

from institution import create_app


def test_purge_is_authorized_idempotent_and_refuses_a_new_record_hold(tmp_path):
    key = "synthetic-trash-operator-credential"
    db = tmp_path / "workspace.sqlite"
    (tmp_path / "manifest.json").write_text(json.dumps(dict(institution="Station", schema=1, works=[])))
    app = create_app(tmp_path, db, key, "Station")
    with ExitStack() as cleanup:
        for name, callback in app.extensions.items():
            if name.startswith("stop_") and callable(callback):
                cleanup.callback(callback)
        # Hold the worker lock so reconciliation cannot alter the seeded states.
        receipts = db.parent / (db.stem + "-receipts")
        cleanup.enter_context(FileLock(str(receipts / "worker.lock"), timeout=10))
        with closing(sqlite3.connect(db)) as con, con:
            for work, state in (("one", "deleted"), ("two", "deleted"), ("three", "withdrawing")):
                con.execute("INSERT INTO library_deletion(id,kind,item,title,actor,deleted_at,state) VALUES(?,?,?,?,?,?,?)",
                            (work, "work", work, work, "operator", time.time(), state))
                con.execute("INSERT INTO library_deleted_item VALUES('work',?,?)", (work, work))
            con.execute("INSERT INTO route VALUES('work','two','/retained','Public record',1,NULL)")
        client = app.test_client()
        trash = "/api/library/recently-deleted"
        auth = {"Authorization": "Bearer " + key}
        assert client.delete(trash + "/one").status_code == 403
        assert client.delete(trash + "/two", headers=auth).status_code == 409
        assert client.delete(trash + "/three", headers=auth).status_code == 409
        assert client.delete(trash + "/one", headers=auth).status_code == 204
        assert client.delete(trash + "/one", headers=auth).status_code == 204
        assert client.post(trash + "/one/restore", headers=auth).status_code == 410
        assert {row["id"] for row in client.get(trash, headers=auth).json} == {"two", "three"}
        with closing(sqlite3.connect(db)) as con:
            assert con.execute("SELECT actor FROM library_purge").fetchall() == [("operator",)]
            assert con.execute("SELECT count(*) FROM library_deleted_item").fetchone()[0] == 3
