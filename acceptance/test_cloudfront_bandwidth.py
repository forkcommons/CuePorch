"""CloudFront logs are imported atomically, deduplicated and kept separate from origin bytes."""
from contextlib import ExitStack, closing
from datetime import datetime, timezone
import json
import sqlite3
from uuid import uuid4

from institution import create_app


def test_edge_log_reports_revoked_links_once_with_no_viewer_data(tmp_path):
    db = tmp_path / "workspace.sqlite"
    key = "synthetic-cloudfront-operator-credential"
    auth = {"Authorization": "Bearer " + key}
    (tmp_path / "manifest.json").write_text(json.dumps(dict(institution="Station", schema=1, works=[])))
    app = create_app(tmp_path, db, key, "Station")
    link, work = str(uuid4()), str(uuid4())
    day = datetime.now(timezone.utc).date().isoformat()
    header = "#Fields: date cs-method cs(Host) cs-uri-stem sc-status sc-bytes x-edge-request-id cs(Cookie)"
    def record(identity, size, method="GET", status=206):
        return f"{day}\t{method}\tcdn.example\t/file-links/{link}/240p.mp4\t{status}\t{size}\t{identity}\tsecret-cookie"
    with ExitStack() as cleanup:
        for name, callback in app.extensions.items():
            if name.startswith("stop_") and callable(callback):
                cleanup.callback(callback)
        with closing(sqlite3.connect(db)) as con, con:
            con.execute("INSERT INTO video_file_link VALUES(?,?, 'v','public','digest','ready','[]',NULL)", (link, work))
            con.execute("DELETE FROM video_file_link WHERE id=?", (link,))
        client = app.test_client()
        path = "/api/analytics/cloudfront-import"
        def upload(*lines):
            return client.post(path, headers=auth, json={"log": "\n".join((header, *lines))})
        assert client.post(path, json={"log": header}).status_code == 403
        assert client.post(path, headers=auth | {"Origin":"https://foreign.test"}, json={"log":header}).status_code == 403
        assert upload(record("one", 342), record("invalid", -1)).status_code == 422
        assert upload(record("one", 342), record("other", 99, "HEAD"), record("denied", 100, status=403)).json == {
            "added": 1, "duplicates": 0, "skipped": 2}
        assert upload(record("one", 342), record("two", 124)).json["duplicates"] == 1
        report = "/api/analytics/bandwidth-report"
        assert client.post(report, headers=auth, json={}).json["totals"]["total_bytes"] == 0
        assert client.post(report, headers=auth, json={"bandwidth_source":"cloudfront"}).json["totals"]["total_bytes"] == 466
        with closing(sqlite3.connect(db)) as con:
            assert "secret-cookie" not in repr(con.execute("SELECT * FROM cdn_bandwidth").fetchall())
