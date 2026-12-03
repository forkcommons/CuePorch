"""Private, source-bound manual follow-up for Vimeo cutover resources.

A saved disposition explains what the operator will do by hand. It never
changes the resource state, creates a destination record, grants access, or
claims that the source was transferred. The source account and resource
identity are part of the storage key, so a note cannot carry across accounts
or workspaces.
"""

import re
import time

from flask import abort


SCHEMA = """
CREATE TABLE IF NOT EXISTS vimeo_cutover_disposition(
    account TEXT NOT NULL,
    resource TEXT NOT NULL,
    source_id TEXT NOT NULL,
    source_uri TEXT NOT NULL,
    disposition TEXT NOT NULL,
    note TEXT NOT NULL,
    actor TEXT NOT NULL,
    updated REAL NOT NULL,
    PRIMARY KEY(account, resource, source_id)
);
"""
RESOURCES = ("group",)
DISPOSITIONS = ("manual recreation", "owner input needed", "not migrating")
SOURCE_ID = re.compile(r"[0-9]{1,24}")
MAX_NOTE = 1000
MAX_URI = 500


def _source(resource, source_id):
    if resource not in RESOURCES:
        abort(404, "That cutover resource type has no manual disposition.")
    if not isinstance(source_id, str) or SOURCE_ID.fullmatch(source_id) is None:
        abort(422, "Choose a Vimeo resource with a numeric source identifier.")
    return source_id


def _payload(row):
    return dict(
        disposition=row["disposition"],
        note=row["note"],
        source_uri=row["source_uri"],
        updated=row["updated"],
    )


def records(con, account, resource):
    """Return saved manual dispositions keyed by source identifier."""
    if not account or resource not in RESOURCES:
        return {}
    return {
        row["source_id"]: _payload(row)
        for row in con.execute(
            """SELECT source_id, source_uri, disposition, note, updated
               FROM vimeo_cutover_disposition
               WHERE account=? AND resource=? ORDER BY source_id""",
            (account, resource),
        )
    }


def annotate(con, account, resource, items):
    """Attach saved manual dispositions without changing the resource state."""
    saved = records(con, account, resource)
    if not saved:
        return
    for item in items:
        record = saved.get(item.get("source_id"))
        if record is not None:
            item["manual_disposition"] = record


def save(con, account, resource, source_id, source_uri, disposition, note, actor):
    """Create or replace one source-bound manual disposition."""
    source_id = _source(resource, source_id)
    if disposition not in DISPOSITIONS:
        abort(422, "Choose a supported manual disposition.")
    if not isinstance(note, str) or not 1 <= len(note.strip()) <= MAX_NOTE:
        abort(422, f"Enter a manual follow-up note of up to {MAX_NOTE} characters.")
    if not isinstance(source_uri, str) or not 1 <= len(source_uri.strip()) <= MAX_URI:
        abort(422, "The source resource identity is unavailable.")
    if not isinstance(actor, str) or not actor:
        abort(403)
    source_uri = source_uri.strip()
    now = time.time()
    con.execute(
        """INSERT INTO vimeo_cutover_disposition
               (account, resource, source_id, source_uri, disposition, note, actor, updated)
           VALUES(?,?,?,?,?,?,?,?)
           ON CONFLICT(account, resource, source_id) DO UPDATE SET
               source_uri=excluded.source_uri,
               disposition=excluded.disposition,
               note=excluded.note,
               actor=excluded.actor,
               updated=excluded.updated""",
        (account, resource, source_id, source_uri, disposition, note.strip(), actor, now),
    )
    return dict(resource=resource, source_id=source_id, source_uri=source_uri,
                disposition=disposition, note=note.strip(), updated=now)


def clear(con, account, resource, source_id):
    """Remove one manual disposition. The underlying resource is unchanged."""
    source_id = _source(resource, source_id)
    con.execute(
        "DELETE FROM vimeo_cutover_disposition WHERE account=? AND resource=? AND source_id=?",
        (account, resource, source_id),
    )
    return dict(resource=resource, source_id=source_id, cleared=True)
