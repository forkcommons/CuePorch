"""Reconstruct private Event Series from account-bound owner inventories."""

import json
import re

from flask import abort

import event_series_pages
from library_interactivity import text_field


SCHEMA = """
CREATE TABLE IF NOT EXISTS vimeo_event_series_cutover(
    account TEXT NOT NULL,
    source_id TEXT NOT NULL,
    definition TEXT NOT NULL,
    series TEXT UNIQUE,
    PRIMARY KEY(account, source_id)
);
"""
MAX_BYTES = 128 * 1024
SERIES_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,79}")
EVENT_ID = re.compile(r"[0-9]{1,24}")


def definitions(document, account):
    if (not isinstance(document, dict) or set(document) != {"version", "account", "series"}
            or type(document["version"]) is not int or document["version"] != 1):
        abort(422, "Choose a version 1 Vimeo Event Series inventory.")
    if document["account"] != account:
        abort(409, "This Event Series inventory belongs to another Vimeo account.")
    entries = document["series"]
    if not isinstance(entries, list) or not 1 <= len(entries) <= 100:
        abort(422, "List one to 100 source series.")
    seen = set()
    for entry in entries:
        if (not isinstance(entry, dict)
                or set(entry) - {"source_id", "title", "description", "event_ids", "membership_complete"}):
            abort(422, "Use only supported Event Series inventory fields.")
        source_id = entry.get("source_id")
        events = entry.get("event_ids")
        complete = entry.get("membership_complete")
        if not isinstance(source_id, str) or not SERIES_ID.fullmatch(source_id) or source_id in seen:
            abort(422, "Each Vimeo Event Series needs a distinct source identifier.")
        if (type(complete) is not bool or not isinstance(events, list) or len(events) > 100
                or any(not isinstance(event, str) or not EVENT_ID.fullmatch(event) for event in events)
                or len(set(events)) != len(events)):
            abort(422, "List up to 100 distinct Vimeo event IDs in order and specify whether membership is complete.")
        seen.add(source_id)
        title = text_field(entry.get("title"), "a series title", 128, True)
        description = entry.get("description")
        if "description" in entry:
            description = text_field(description, "a series description", 5000)
        yield source_id, dict(title=title, description=description, event_ids=events, membership_complete=complete)


def capture(con, account, document):
    for source_id, definition in definitions(document, account):
        prior = con.execute("SELECT definition FROM vimeo_event_series_cutover WHERE account=? AND source_id=?",
                            (account, source_id)).fetchone()
        if (prior and not definition["membership_complete"]
                and json.loads(prior["definition"])["membership_complete"]):
            continue
        con.execute("""INSERT INTO vimeo_event_series_cutover(account,source_id,definition) VALUES(?,?,?)
            ON CONFLICT(account,source_id) DO UPDATE SET definition=excluded.definition""",
                    (account, source_id, json.dumps(definition)))


def entries(con, account):
    return con.execute("""SELECT m.source_id, m.definition, m.series AS destination, d.settings
        FROM vimeo_event_series_cutover m LEFT JOIN live_series_page d ON d.id=m.series
        WHERE m.account=? ORDER BY m.source_id""", (account,)).fetchall()


def event_targets(con, account):
    return dict(con.execute("""SELECT m.source_id, m.event FROM vimeo_live_event_cutover m
        JOIN live_event e ON e.id=m.event WHERE m.account=?""", (account,)).fetchall())


def pending(definition, targets):
    return [event for event in definition["event_ids"] if event not in targets]


def create_ready(con, account):
    waiting = [row for row in entries(con, account) if row["destination"] is None]
    if not waiting:
        return
    targets = event_targets(con, account)
    for row in waiting:
        definition = json.loads(row["definition"])
        if not definition["membership_complete"] or pending(definition, targets):
            continue
        draft = event_series_pages.create_private_draft(
            con, title=definition["title"], description=definition["description"] or "",
            events=[targets[event] for event in definition["event_ids"]],
        )
        con.execute("UPDATE vimeo_event_series_cutover SET series=? WHERE account=? AND source_id=?",
                    (draft["id"], account, row["source_id"]))


def reconciliation(con, account):
    rows = entries(con, account)
    if not rows:
        return []
    targets = event_targets(con, account)
    result = []
    for row in rows:
        definition = json.loads(row["definition"])
        missing = pending(definition, targets)
        local = json.loads(row["settings"]) if row["settings"] else None
        if row["destination"] and local is None:
            state = "removed locally"
        elif not definition["membership_complete"]:
            state = "source membership incomplete"
        elif missing:
            state = "event mappings needed"
        elif local is None:
            state = "ready to reconstruct"
        elif (local["events"] != [targets[event] for event in definition["event_ids"]]
              or local["title"] != definition["title"]
              or (definition["description"] is not None and local["description"] != definition["description"])):
            state = "destination differs"
        else:
            state = "mapped"
        result.append(dict(source_id=row["source_id"], title=definition["title"], state=state,
                           target=row["destination"] if local is not None else None,
                           event_count=len(definition["event_ids"]), missing=missing))
    return result
