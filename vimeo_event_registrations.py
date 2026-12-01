"""Archive owner-supplied registration records without enrolling viewers."""

import csv
from io import StringIO
import json

from flask import Response, abort, request

from browser_account_security import private, same_origin, secure_site
from library_registration import csv_cell
import registration_csv
from vimeo_registration_history import identity


SCHEMA = """
CREATE TABLE IF NOT EXISTS vimeo_event_registrant_history(
 event TEXT NOT NULL, opens INTEGER NOT NULL, email_key TEXT NOT NULL, registered_at TEXT NOT NULL,
 record TEXT NOT NULL, PRIMARY KEY(event, opens, email_key, registered_at));
"""

FIELDS = [
    dict(id=name, label=label, required=required, type="text")
    for name, label, required in (
        ("email", "Email", True),
        ("registered_at", "Registration Date (UTC)", False),
        ("first_name", "First name", False),
        ("last_name", "Last name", False),
        ("attendee_status", "Attendee status", False),
        ("email_opt_out", "Email opt-out", False),
        ("marketing_consent", "Marketing consent", False),
    )
]


def flag(value, line):
    normalized = value.casefold()
    if normalized in ("yes", "true", "1"):
        return "yes"
    if normalized in ("no", "false", "0"):
        return "no"
    if normalized:
        abort(422, f"Use yes/no, true/false, or 1/0 for the consent fields on CSV line {line}.")
    return ""


def preserve_choices(old, new):
    for field, restrictive in (("email_opt_out", "yes"), ("marketing_consent", "no")):
        if old.get(field) == restrictive or (old.get(field) and not new.get(field)):
            new[field] = old[field]
    return old | {key: value for key, value in new.items() if value}


def import_rows(con, uid, opens, headers, rows):
    if "mapping" not in request.form:
        abort(422, "Preview the file and match its columns before archiving.")
    assigned = registration_csv.mapping(request.form["mapping"], FIELDS, headers)
    if len({index for index, _ in assigned.values()}) != len(assigned):
        abort(422, "Match each archived field to a separate CSV column.")
    entries = {}
    for line, cells in rows:
        item = registration_csv.attendee_fields(line, cells, assigned)
        if any(len(value) > 2048 or "\0" in value for value in item.values()):
            abort(422, f"CSV line {line} contains a cell with invalid text.")
        item["email"], item["registered_at"] = identity(
            item["email"], item.get("registered_at", ""), line, date_required=False,
        )
        for field in ("email_opt_out", "marketing_consent"):
            if field in item:
                item[field] = flag(item[field], line)
        key = (item["email"].casefold(), item["registered_at"])
        entries[key] = preserve_choices(entries.get(key, {}), item)
    added = updated = 0
    for key, item in entries.items():
        scope = (uid, opens, *key)
        prior = con.execute("""SELECT record FROM vimeo_event_registrant_history
            WHERE event=? AND opens=? AND email_key=? AND registered_at=?""", scope).fetchone()
        if prior:
            old = json.loads(prior["record"])
            merged = preserve_choices(old, item)
            if merged != old:
                con.execute("""UPDATE vimeo_event_registrant_history SET record=?
                    WHERE event=? AND opens=? AND email_key=? AND registered_at=?""", (json.dumps(merged), *scope))
                updated += 1
        else:
            con.execute("INSERT INTO vimeo_event_registrant_history VALUES(?,?,?,?,?)", (*scope, json.dumps(item)))
            added += 1
    return private(dict(added=added, updated=updated, existing=len(entries) - added - updated,
                        duplicates=len(rows) - len(entries)))


def register(app, tx, staff, read, selected_open, public_origin):
    @app.route("/api/live-events/<uid>/<int:opens>/registration/vimeo-history", methods=["GET", "POST"])
    def event_vimeo_registration_history(uid, opens):
        staff()
        secure = secure_site(public_origin)
        if request.method == "POST":
            same_origin(secure)
            request.max_content_length = registration_csv.MAX_BYTES + 32768
            headers, rows = registration_csv.read_file(request.files.get("attendees"))
        with tx() as con:
            row, event = read(con, uid)
            selected_open(event, opens)
            if not con.execute("SELECT 1 FROM vimeo_live_event_cutover WHERE event=?", (uid,)).fetchone():
                abort(404)
            if request.method == "POST":
                if request.form.get("preview") == "1":
                    return private(dict(headers=headers, fields=FIELDS, mapping=registration_csv.suggested(FIELDS, headers),
                                        revision=row["revision"], rows=len(rows)))
                if request.form.get("revision") != row["revision"]:
                    abort(409, "The event changed. Reopen the CSV mapping for this occurrence.")
                return import_rows(con, uid, opens, headers, rows)
            records = con.execute("""SELECT record FROM vimeo_event_registrant_history WHERE event=? AND opens=?
                ORDER BY registered_at, email_key""", (uid, opens))
            buf = StringIO()
            writer = csv.writer(buf)
            writer.writerow([column["label"] for column in FIELDS])
            for (raw,) in records:
                item = json.loads(raw)
                writer.writerow([csv_cell(item.get(column["id"], "")) for column in FIELDS])
        return Response(buf.getvalue(), mimetype="text/csv", headers={
            "Cache-Control": "private, no-store",
            "Content-Disposition": f'attachment; filename="vimeo-event-registration-history-{opens}.csv"',
        })
