"""Exercise a large synthetic team through the Owner's capacity, roster and export APIs."""
import csv
import json
import sqlite3
from contextlib import ExitStack, closing
from io import StringIO
from time import perf_counter

import requests
from werkzeug.serving import make_server
from institution import create_app
from test_drive_import import QuietHandler, service_worker


def test_large_team_reconciles_capacity_roster_and_export(tmp_path, record_testsuite_property):
    total = 10_000
    db = tmp_path / "station.sqlite"
    key = "test-only-capacity-credential-for-large-roster"
    (tmp_path / "manifest.json").write_text(json.dumps(dict(institution="station", schema=1, works=[])))
    app = create_app(tmp_path, db, key, "station")
    auth = {"Authorization": "Bearer " + key}
    with ExitStack() as cleanup:
        for name, stop in app.extensions.items():
            if name.startswith("stop_") and callable(stop):
                cleanup.callback(stop)
        with closing(sqlite3.connect(db)) as con, con:
            con.executemany("INSERT INTO team_member VALUES(?,?,?,?,?,?,?)", (
                (str(i), f"member{i}@example.test", f"Member {i:05}", "viewer", "", 1600000000, None)
                for i in range(total)))
            con.execute("INSERT INTO team_group VALUES('crew','Crew','r1')")
            con.execute("INSERT INTO team_group_role VALUES('crew','contributor')")
            con.executemany("INSERT INTO team_group_member VALUES('crew',?)", ((str(i),) for i in range(4000)))
            con.execute("INSERT INTO team_member_role_override VALUES('0')")
            con.execute("UPDATE team_member SET removed=1600000010 WHERE id='1'")
        server = make_server("127.0.0.1", 0, app, threaded=True, request_handler=QuietHandler)
        cleanup.enter_context(service_worker(server))
        origin = f"http://127.0.0.1:{server.server_port}"
        def read(path):
            start = perf_counter()
            response = requests.get(origin + path, headers=auth, timeout=30)
            response.raise_for_status()
            record_testsuite_property(path, f"{(perf_counter()-start)*1000:.0f} ms, {len(response.content)} bytes")
            return response

        capacity = read("/api/workspace/capacity").json()["team"]
        assert capacity["active"] == total - 1
        assert capacity["roles"]["viewer"] == 6001 and capacity["roles"]["contributor"] == 3998
        members = read("/api/team/members").json()["members"]
        assert len(members) == total
        exported = list(csv.DictReader(StringIO(read("/api/team/roster.csv").text)))
        assert {m["email"] for m in members} == {r["Email"] for r in exported}
        assert len(exported) == total
        assert sum(r["Status"] == "Removed" for r in exported) == 1
        assert sum(r["Role"] == "contributor" and r["Status"] == "Accepted" for r in exported) == 3998
        assert requests.get(origin + "/api/team/roster.csv", timeout=5).status_code in (401,403)
