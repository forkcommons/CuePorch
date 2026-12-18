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
RESOURCES = (
    "folder",
    "video",
    "video metadata",
    "video version",
    "version text track",
    "version audio track",
    "chapter",
    "review link",
    "showcase",
    "channel",
    "showcase video",
    "channel video",
    "group",
    "workspace branding",
    "form",
    "analytics",
    "public catalog link",
    "collaborator",
    "live event",
    "event registration",
    "event registrants",
    "event recording",
    "event replay",
    "event series",
)
DISPOSITIONS = ("manual recreation", "owner input needed", "not migrating")
CATEGORIES = ("migrated", "owner-export", "reconstructed", "unavailable")
SOURCE_ID = re.compile(r"/?[A-Za-z0-9][A-Za-z0-9/_.:@=-]{0,239}")
MAX_NOTE = 1000
MAX_URI = 500
OWNER_EXPORT_STATES = (
    "owner export needed",
    "owner_file_needed",
    "owner file needed",
    "owner file or source access needed",
    "requires manual setup",
    "requires manual attachment",
    "requires manual mapping",
    "requires source review",
    "owner input needed",
)
RECONSTRUCTED_STATES = (
    "requires private draft",
    "mapped private draft",
    "ready to reconstruct",
    "destination differs",
    "requires manual recreation",
    "event mappings needed",
    "requires event mapping",
)
UNAVAILABLE_STATES = (
    "inventory incomplete",
    "unavailable",
    "not playable",
    "held or withdrawn",
    "unmapped",
    "missing from destination collection",
    "destination media unavailable",
    "removed locally",
    "private draft removed locally",
    "source membership incomplete",
    "not migrating",
    "not public",
    "not transferred",
)
MIGRATED_STATES = (
    "local playback ready",
    "configured locally",
    "captions retained",
    "no captions retained",
    "archived",
    "recovered at transfer",
    "retained",
    "mapped",
    "existing",
    "local",
)


def category(resource, state, target="", manual=None):
    """Classify one source resource into a cutover disposition category.

    A saved manual follow-up always wins over the observed source state:
    manual recreation is a reconstruction, owner input needed is an owner
    export dependency, and not migrating is unavailable in CuePorch.
    """
    if manual:
        label = manual.get("disposition") if isinstance(manual, dict) else manual
        if label == "manual recreation":
            return "reconstructed"
        if label == "owner input needed":
            return "owner-export"
        if label == "not migrating":
            return "unavailable"
    text = (state or "").casefold().replace("_", " ").strip()
    if not text:
        return "unavailable"
    if resource == "event series" and text == "mapped":
        return "reconstructed"
    if resource == "public catalog link":
        if text in ("ready", "pending"):
            return "reconstructed"
        if text in ("existing", "local"):
            return "migrated"
        return "unavailable"
    if any(term in text for term in OWNER_EXPORT_STATES):
        return "owner-export"
    if any(term in text for term in RECONSTRUCTED_STATES):
        return "reconstructed"
    if any(term in text for term in UNAVAILABLE_STATES):
        return "unavailable"
    if any(term in text for term in MIGRATED_STATES):
        return "migrated"
    return "migrated" if target else "unavailable"


def summarize(rows):
    """Return category totals, per-resource breakdown and manual count."""
    totals = {name: 0 for name in CATEGORIES}
    resources = {}
    manual = 0
    total = 0
    for row in rows:
        total += 1
        name = row.get("category", "unavailable")
        totals[name] = totals.get(name, 0) + 1
        bucket = resources.setdefault(row.get("resource", ""), {key: 0 for key in CATEGORIES})
        bucket[name] = bucket.get(name, 0) + 1
        if row.get("manual_disposition"):
            manual += 1
    return dict(total=total, categories=totals, resources=resources, manual=manual)


def _source(resource, source_id):
    if resource not in RESOURCES:
        abort(404, "That cutover resource type has no manual disposition.")
    if (not isinstance(source_id, str) or SOURCE_ID.fullmatch(source_id) is None
            or ".." in source_id or "//" in source_id):
        abort(422, "Choose a Vimeo resource with a valid source identifier.")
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
