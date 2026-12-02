"""Import CloudFront edge-delivery measurements without retaining viewer identifiers."""
from datetime import date
from hashlib import sha256
import re

from flask import abort, request
from browser_account_security import same_origin
from library_file_links import FILES


REQUIRED = {"date", "sc-bytes", "cs-method", "cs(Host)", "cs-uri-stem", "sc-status", "x-edge-request-id"}
SCHEMA = """
CREATE TABLE IF NOT EXISTS cdn_bandwidth(
 request_hash BLOB PRIMARY KEY, day TEXT NOT NULL, item TEXT NOT NULL,
 kind TEXT NOT NULL, bytes INTEGER NOT NULL);
CREATE INDEX IF NOT EXISTS cdn_bandwidth_day ON cdn_bandwidth(day,item);
"""


def register(app, tx, staff):
    @app.post("/api/analytics/cloudfront-import")
    def import_log():
        staff()
        same_origin(request.is_secure)
        if not request.is_json:
            abort(415)
        if request.content_length is None or request.content_length > 8_000_000:
            abort(413)
        body = request.get_json()
        log = body.get("log") if isinstance(body, dict) else None
        if not isinstance(log, str) or len(log) > 1_000_000:
            abort(422, "Choose a plain text CloudFront log up to 1 MB.")
        fields = None
        added = duplicates = skipped = 0
        with tx() as con:
            for number, line in enumerate(log.splitlines(), 1):
                if line.startswith("#Fields:"):
                    fields = line[8:].split()
                    if not REQUIRED.issubset(fields) or len(set(fields)) != len(fields):
                        abort(422, "The CloudFront field header is incomplete.")
                elif line and not line.startswith("#"):
                    cells = line.split("\t")
                    if fields is None or len(fields) != len(cells):
                        abort(422, f"Invalid CloudFront record on line {number}.")
                    row = dict(zip(fields, cells))
                    path = re.fullmatch(r"/file-links/([a-f\d-]{36})/([^/]+)", row["cs-uri-stem"])
                    if row["cs-method"] != "GET" or row["sc-status"] not in ("200", "206") or not path or not FILES.fullmatch(path[2]):
                        skipped += 1
                        continue
                    link = con.execute("""SELECT work FROM video_file_link WHERE id=?
                        UNION ALL SELECT work FROM cdn_link_history WHERE id=? LIMIT 1""", (path[1], path[1])).fetchone()
                    if not link:
                        skipped += 1
                        continue
                    try:
                        day = date.fromisoformat(row["date"]).isoformat()
                        size = int(row["sc-bytes"])
                        if size < 0 or size > 2**50 or row["x-edge-request-id"] in ("", "-"):
                            raise ValueError()
                    except ValueError:
                        abort(422, f"Invalid CloudFront measurement on line {number}.")
                    identity = sha256((row["cs(Host)"].lower() + "\t" + row["x-edge-request-id"]).encode()).digest()
                    inserted = con.execute("INSERT OR IGNORE INTO cdn_bandwidth VALUES(?,?,?,'vod',?)",
                                           (identity, day, link[0], size)).rowcount
                    added += inserted
                    duplicates += 1 - inserted
            if fields is None:
                abort(422, "The CloudFront field header is missing.")
        return {"added": added, "duplicates": duplicates, "skipped": skipped}
