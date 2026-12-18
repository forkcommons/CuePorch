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
ENTRY_FIELDS = {"source_id", "title", "description", "event_ids", "membership_complete"}
BOUNDARY = (
    "CuePorch 0.5.0 uses an operator-supplied Event Series inventory and does not call a Vimeo "
    "Series API or discover series automatically."
)
DETAILS = {
    "removed locally": (
        "The saved CuePorch series was deleted locally. The source inventory is unchanged; review "
        "the deletion before creating a replacement."
    ),
    "source membership incomplete": (
        "The owner-supplied inventory marks membership incomplete. CuePorch will not create a "
        "partial series; supply the full Vimeo event list."
    ),
    "event mappings needed": (
        "Map the remaining listed Vimeo events to CuePorch events in Live Events before CuePorch "
        "creates a private series."
    ),
    "ready to reconstruct": (
        "All listed events are mapped and membership is complete. CuePorch will create a private "
        "series draft on the next inventory import."
    ),
    "destination differs": (
        "The CuePorch series was edited locally and no longer matches the saved owner inventory. "
        "Local edits are preserved."
    ),
    "mapped": "The private CuePorch series matches the saved owner inventory.",
}


def definitions(document, account):
    if not isinstance(document, dict):
        abort(422, "Choose a version 1 Vimeo Event Series inventory as a JSON object.")
    missing_fields = {"version", "account", "series"} - set(document)
    if missing_fields:
        abort(422, "Event Series inventory needs " + ", ".join(sorted(missing_fields)) + " fields.")
    unknown_fields = set(document) - {"version", "account", "series"}
    if unknown_fields:
        abort(422, "Unsupported Event Series inventory fields: " + ", ".join(sorted(unknown_fields)) + ".")
    if type(document["version"]) is not int or document["version"] != 1:
        abort(422, "Choose a version 1 Vimeo Event Series inventory.")
    if document["account"] != account:
        abort(409, "This Event Series inventory belongs to another Vimeo account.")
    entries = document["series"]
    if not isinstance(entries, list):
        abort(422, "The series field must be a list of one to 100 source series.")
    if not 1 <= len(entries) <= 100:
        abort(422, "List one to 100 source series.")
    seen = set()
    for entry in entries:
        if not isinstance(entry, dict):
            abort(422, "Each Event Series entry must be a JSON object.")
        unknown = set(entry) - ENTRY_FIELDS
        if unknown:
            abort(422, "Unsupported Event Series fields: " + ", ".join(sorted(unknown)) + ".")
        missing = {"source_id", "title", "event_ids", "membership_complete"} - set(entry)
        if missing:
            abort(422, "Each Event Series entry needs " + ", ".join(sorted(missing)) + ".")
        source_id = entry["source_id"]
        events = entry["event_ids"]
        complete = entry["membership_complete"]
        if not isinstance(source_id, str) or not SERIES_ID.fullmatch(source_id):
            abort(422, "Each Vimeo Event Series needs a source_id using 1 to 80 letters, digits, "
                       "hyphens or underscores.")
        if source_id in seen:
            abort(422, f"Vimeo Event Series source_id '{source_id}' is listed more than once.")
        if type(complete) is not bool:
            abort(422, "Specify membership_complete as true or false for each Vimeo Event Series.")
        if not isinstance(events, list):
            abort(422, "List event_ids as a JSON array in display order.")
        if len(events) > 100:
            abort(422, "List up to 100 Vimeo event IDs in each Event Series.")
        if any(not isinstance(event, str) or not EVENT_ID.fullmatch(event) for event in events):
            abort(422, "Vimeo event IDs must be numeric strings of 1 to 24 digits.")
        if len(set(events)) != len(events):
            abort(422, "List distinct Vimeo event IDs in each Event Series; remove duplicates.")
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
                           event_count=len(definition["event_ids"]), missing=missing,
                           detail=DETAILS[state]))
    return result
