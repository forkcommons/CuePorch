"""Retain seller-supplied Vimeo On Demand exports privately on the installation."""
import csv
import json
from hashlib import sha256
from io import StringIO

from flask import Response, abort, request
from browser_account_security import private, same_origin, secure_site

SCHEMA = """
CREATE TABLE IF NOT EXISTS vimeo_seller_export(
 digest TEXT NOT NULL, kind TEXT NOT NULL, label TEXT NOT NULL, rows INTEGER NOT NULL,
 content BLOB NOT NULL, PRIMARY KEY(kind,digest));
CREATE TABLE IF NOT EXISTS vimeo_seller_reference(kind TEXT NOT NULL, digest TEXT NOT NULL,
 storefront TEXT NOT NULL, purchase_ref TEXT NOT NULL, PRIMARY KEY(kind,digest,storefront,purchase_ref));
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
        storefront = request.form.get("storefront", "").strip()
        purchase = request.form.get("purchase_reference", "").strip()
        if any(len(value) > 200 or any(ord(c) < 32 for c in value) for value in (storefront, purchase)):
            abort(422, "Use a single line up to 200 characters for each source reference.")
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
            if storefront or purchase:
                con.execute("INSERT OR IGNORE INTO vimeo_seller_reference VALUES(?,?,?,?)", (kind, digest, storefront, purchase))
            return private(dict(digest=digest, rows=count), 201 if saved.rowcount else 200)

    @app.get("/api/migration/seller-exports/closure.json")
    def seller_closure_report():
        credential_owner()
        same_origin(secure_site(origin))
        with tx() as con:
            exports = {(row["kind"], row["digest"]): dict(row, references=[]) for row in con.execute(
                "SELECT kind,digest,label,rows,length(content) AS bytes FROM vimeo_seller_export ORDER BY kind,label,digest")}
            for kind, digest, storefront, purchase in con.execute(
                    "SELECT kind,digest,storefront,purchase_ref FROM vimeo_seller_reference ORDER BY storefront,purchase_ref"):
                exports[kind, digest]["references"].append({"storefront": storefront, "purchase_reference": purchase})
        record = {"schema": 1, "service": "Vimeo On Demand", "announced_shutdown_date": "2026-11-20",
                  "vendor_notice": "https://help.vimeo.com/hc/en-us/articles/12427368118417-Get-paid-with-Vimeo-On-Demand",
                  "retained_seller_reports": list(exports.values()),
                  "transfer_exceptions": [
                      {"category": category, "status": "not_transferred", "reason": reason}
                      for category, reason in (
                          ("purchases", "Seller reports do not establish current playback rights."),
                          ("rentals", "Remaining rental terms and playback rights are unavailable."),
                          ("subscriptions", "No recurring payment or subscriber authorization was transferred."),
                          ("payouts", "Settlement remains with the original merchant and payment provider."),
                          ("refunds", "CuePorch cannot refund a payment collected by another merchant."),
                          ("watch_history", "Seller records do not contain a verified buyer viewing history."),
                      )]}
        return private(Response(json.dumps(record, indent=2), mimetype="application/json", headers={
            "Content-Disposition": "attachment; filename=cueporch-vod-closure.json"}))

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
