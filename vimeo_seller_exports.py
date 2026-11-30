"""Retain seller-supplied Vimeo On Demand exports privately on the installation."""
import csv
from hashlib import sha256
from io import StringIO

from flask import Response, abort, request
from browser_account_security import private, same_origin, secure_site

SCHEMA = """
CREATE TABLE IF NOT EXISTS vimeo_seller_export(
 digest TEXT NOT NULL, kind TEXT NOT NULL, label TEXT NOT NULL, rows INTEGER NOT NULL,
 content BLOB NOT NULL, PRIMARY KEY(kind,digest));
"""
KINDS = {"sales", "fans", "analytics"}
LIMIT = 16 * 1024 * 1024


def register(app, tx, credential_owner, origin):
    @app.route("/api/migration/seller-exports", methods=["GET", "POST"])
    def seller_exports():
        credential_owner()
        same_origin(secure_site(origin))
        if request.method in ("GET", "HEAD"):
            with tx() as con:
                rows = con.execute("SELECT kind,digest,label,rows,length(content) AS bytes FROM vimeo_seller_export ORDER BY kind,label,digest")
                return private({"exports": [dict(r) for r in rows]})
        request.max_content_length = LIMIT + 65536
        kind = request.form.get("kind", "")
        label = request.form.get("label", "").strip()
        upload = request.files.get("file")
        if kind not in KINDS or not 1 <= len(label) <= 200 or not upload:
            abort(422, "Choose a report type, a reference and its CSV file.")
        data = upload.read(LIMIT + 1)
        if len(data) > LIMIT:
            abort(413, "Choose a CSV file of 16 MiB or less.")
        try:
            reader = csv.reader(StringIO(data.decode("utf-8-sig"), newline=""), strict=True)
            header = next(reader, None)
            if not header or not all(h.strip() for h in header) or b"\0" in data:
                raise ValueError()
            count = 0
            for row in reader:
                if row:
                    if len(row) != len(header):
                        raise ValueError()
                    count += 1
        except (ValueError, csv.Error):
            abort(422, "Choose a UTF-8 CSV with a header and consistent columns.")
        digest = sha256(data).hexdigest()
        with tx() as con:
            saved = con.execute("INSERT OR IGNORE INTO vimeo_seller_export VALUES(?,?,?,?,?)", (digest, kind, label, count, data))
            return private(dict(digest=digest, rows=count), 201 if saved.rowcount else 200)

    @app.get("/api/migration/seller-exports/<kind>/<digest>")
    def seller_export_file(kind, digest):
        credential_owner()
        same_origin(secure_site(origin))
        with tx() as con:
            row = con.execute("SELECT content FROM vimeo_seller_export WHERE kind=? AND digest=?", (kind,digest)).fetchone()
        if row is None:
            abort(404)
        response = Response(row[0], mimetype="application/octet-stream")
        response.headers["Content-Disposition"] = f'attachment; filename="{kind}-{digest}.csv"'
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.cache_control.no_store = True
        return response
