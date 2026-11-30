"""Restore Vimeo live and Event Series bindings from a private portable archive."""

import argparse
from contextlib import closing
import json
from pathlib import Path
import re
import sqlite3
import uuid

from werkzeug.exceptions import HTTPException

from cueporch import checksum
from live_slide_recovery import has_table


EVENT_FIELDS = ("title", "description", "type", "latency", "save_replay", "schedule",
                "dvr_seconds", "archive_replay", "regional_policy", "content_rating")


def export_bindings(db):
    if not has_table(db, "vimeo_live_event_cutover"):
        return {}
    events = [dict(row) for row in db.execute("""
        SELECT m.account,m.source_id,m.event AS id,e.slug,e.created,e.settings
        FROM vimeo_live_event_cutover m JOIN live_event e ON e.id=m.event
        ORDER BY m.account,m.source_id
    """)]
    for row in events:
        settings = json.loads(row["settings"])
        row["settings"] = {name: settings[name] for name in EVENT_FIELDS if name in settings}
    series = [dict(row) for row in db.execute("""
        SELECT m.account,m.source_id,m.series AS id,m.definition,s.slug,s.created,s.settings
        FROM vimeo_event_series_cutover m LEFT JOIN live_series_page s ON s.id=m.series
        ORDER BY m.account,m.source_id
    """)] if has_table(db, "vimeo_event_series_cutover") else []
    event_ids = {event["id"] for event in events}
    for row in series:
        row["definition"] = json.loads(row["definition"])
        if row["settings"] is not None:
            local = json.loads(row["settings"])
            row["settings"] = {name: local[name] for name in ("title", "description", "upcoming_mode")}
            row["settings"]["events"] = [event for event in local["events"] if event in event_ids]
            row["omitted_local_events"] = len(local["events"]) - len(row["settings"]["events"])
    return {"vimeo_live_bindings": {"events": events, "series": series}} if events or series else {}


def identity(row, source_pattern):
    account, source_id = row["account"], row["source_id"]
    if (not re.fullmatch(r"/users/[0-9]+", account)
            or not source_pattern.fullmatch(source_id)):
        raise ValueError("Invalid Vimeo binding identity")
    uid = row["id"]
    if uid is not None and not re.fullmatch(r"[a-f0-9]{32}", uid):
        raise ValueError("Invalid portable destination identity")
    return account, source_id


def available_slug(db, table, row):
    from library_events import SLUG

    slug = row["slug"]
    if (not isinstance(slug, str) or not SLUG.fullmatch(slug)
            or db.execute(f"SELECT 1 FROM {table} WHERE id=? OR slug=?", (row["id"], slug)).fetchone()):
        raise ValueError("Portable event or series conflicts with a destination record")
    if table == "live_event" and has_table(db, "live_deleted_event") and db.execute(
        "SELECT 1 FROM live_deleted_event WHERE id=? OR slug=?", (row["id"], slug)
    ).fetchone():
        raise ValueError("Portable event conflicts with a retired event identity or link")
    return slug


def restore_records(db, bindings):
    import event_series_pages
    import library_events
    import vimeo_event_series

    counts = dict(events=0, series=0, pending_or_removed=0, omitted_local_events=0)
    mapped = {}
    for row in bindings["events"]:
        key = identity(row, vimeo_event_series.EVENT_ID)
        uid = row["id"]
        if uid is None or uid in mapped:
            raise ValueError("Missing or duplicate event identity in the portable archive")
        prior = db.execute("SELECT event FROM vimeo_live_event_cutover WHERE account=? AND source_id=?", key).fetchone()
        if prior:
            mapped[uid] = prior["event"]
            continue
        values = library_events.edit(row["settings"] | dict(visibility="private",
                                     embed_policy=dict(mode="disabled", domains=[])))
        slug = available_slug(db, "live_event", row)
        db.execute("INSERT INTO live_event VALUES(?,?,?,?,NULL,?)",
                   (uid, slug, uuid.uuid4().hex, json.dumps(values | {"cueporch_delivery": True}), row["created"]))
        db.execute("INSERT INTO vimeo_live_event_cutover VALUES(?,?,?)", (*key, uid))
        mapped[uid] = uid
        counts["events"] += 1

    for row in bindings["series"]:
        account, source_id = key = identity(row, vimeo_event_series.SERIES_ID)
        if db.execute("SELECT 1 FROM vimeo_event_series_cutover WHERE account=? AND source_id=?", key).fetchone():
            continue
        entry = dict(source_id=source_id, **row["definition"])
        if entry.get("description") is None:
            entry.pop("description", None)
        (_, definition), = vimeo_event_series.definitions(dict(version=1, account=account, series=[entry]), account)
        uid, local = row["id"], row["settings"]
        if local is not None:
            if uid is None or local["upcoming_mode"] not in ("all", "next", "grouped"):
                raise ValueError("Invalid saved Event Series")
            values = event_series_pages.DEFAULTS | dict(
                events=[mapped[event] for event in local["events"]],
                title=library_events.text_field(local["title"], "a series title", 128, True),
                description=library_events.text_field(local["description"], "a series description", 5000),
                upcoming_mode=local["upcoming_mode"],
            )
            slug = available_slug(db, "live_series_page", row)
            db.execute("INSERT INTO live_series_page VALUES(?,?,?,?,NULL,?)",
                       (uid, slug, uuid.uuid4().hex, json.dumps(values), row["created"]))
            counts["series"] += 1
            counts["omitted_local_events"] += row.get("omitted_local_events", 0)
        else:
            if uid and db.execute("SELECT 1 FROM live_series_page WHERE id=?", (uid,)).fetchone():
                raise ValueError("Removed Event Series conflicts with a destination record")
            counts["pending_or_removed"] += 1
        db.execute("INSERT INTO vimeo_event_series_cutover VALUES(?,?,?,?)",
                   (*key, json.dumps(definition), uid))
    return counts


def restore(archive, database):
    rights = archive / "rights-and-routes.json"
    hashes = json.loads((archive / "SHA256.json").read_text(encoding="utf8"))
    if hashes.get(rights.name) != checksum(rights):
        raise ValueError("Portable rights and routes checksum does not match")
    document = json.loads(rights.read_text(encoding="utf8"))
    if document.get("schema") != 1 or "vimeo_live_bindings" not in document:
        raise ValueError("This archive contains no portable Vimeo live bindings")
    with closing(sqlite3.connect(database.resolve().as_uri() + "?mode=rw", uri=True)) as db, db:
        db.row_factory = sqlite3.Row
        db.execute("BEGIN IMMEDIATE")
        owner = db.execute("SELECT institution FROM owner").fetchone()
        if owner is None or owner[0] != document.get("institution"):
            raise ValueError("Portable archive and destination institutions do not match")
        try:
            return restore_records(db, document["vimeo_live_bindings"])
        except (HTTPException, TypeError, KeyError, sqlite3.IntegrityError) as exc:
            raise ValueError("Invalid or conflicting portable live bindings") from exc


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("archive", type=Path)
    parser.add_argument("database", type=Path)
    args = parser.parse_args()
    try:
        print(json.dumps(restore(args.archive, args.database)))
    except (ValueError, OSError, sqlite3.Error) as exc:
        parser.exit(1, f"{exc}\n")
