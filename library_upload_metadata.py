"""Metadata inherited at ingest by new direct Library videos."""

import json

from flask import abort

import content_rating


SCHEMA = """
CREATE TABLE IF NOT EXISTS library_folder_upload_metadata(
 folder TEXT PRIMARY KEY, settings TEXT NOT NULL);
"""
DEFAULTS = dict(rating="unrated", license=None, allow_public_comments=True)
FIELD = "upload_metadata"


def validate(body):
    from library_details import validate_license

    if not isinstance(body, dict) or body.keys() - DEFAULTS.keys():
        abort(400, "Choose valid upload metadata defaults.")
    if "rating" in body:
        content_rating.validate({"rating": body["rating"]})
    if "license" in body:
        validate_license(body["license"])
    if "allow_public_comments" in body and type(body["allow_public_comments"]) is not bool:
        abort(400, "Choose whether to allow public video comments.")
    return body


def folder_defaults(con, folder):
    """Apply ancestor overrides from the root down, leaving unspecified fields inherited."""
    if not folder:
        return {}, {}
    rows = con.execute("""WITH RECURSIVE ancestors(id,parent,distance) AS (
            SELECT id,parent,0 FROM library_folder WHERE id=?
            UNION ALL
            SELECT f.id,f.parent,a.distance+1 FROM library_folder f JOIN ancestors a ON f.id=a.parent
        ) SELECT a.id,p.settings FROM ancestors a JOIN library_folder_upload_metadata p ON p.folder=a.id
        ORDER BY a.distance DESC""", (folder,))
    own, effective = {}, {}
    for row in rows:
        choices = json.loads(row["settings"])
        effective.update(choices)
        if row["id"] == folder:
            own = choices
    return own, effective


def save_folder_defaults(con, folder, values):
    values = validate(values)
    if values:
        con.execute("""INSERT INTO library_folder_upload_metadata VALUES(?,?)
                       ON CONFLICT(folder) DO UPDATE SET settings=excluded.settings""", (folder, json.dumps(values)))
    else:
        con.execute("DELETE FROM library_folder_upload_metadata WHERE folder=?", (folder,))
