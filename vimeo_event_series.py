"""Reconstruct private Event Series from Vimeo discovery or owner inventories."""

from http.client import HTTPException
import json
import re
from urllib.parse import urlsplit

from flask import abort

import event_series_pages
from library_interactivity import text_field
from vimeo_transfer import SourceFailure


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
ACCOUNT = re.compile(r"/users/[0-9]+")
ENTRY_FIELDS = {"source_id", "title", "description", "event_ids", "membership_complete"}
MAX_SERIES = 100
MAX_EVENTS = 100
MAX_VIDEOS = 1000
SERIES_FIELDS = (
    "uri,name,description,"
    "metadata.connections.events.uri,metadata.connections.events.total,"
    "metadata.connections.live_events.uri,metadata.connections.live_events.total"
)
EVENT_FIELDS = (
    "uri,title,name,"
    "metadata.connections.videos.uri,metadata.connections.videos.total,"
    "metadata.connections.recordings.uri,metadata.connections.recordings.total"
)
VIDEO_FIELDS = "uri"
FALLBACK = "An operator-supplied Event Series JSON inventory remains available as a fallback."
BOUNDARY = (
    "CuePorch 0.6.0 can discover Vimeo Event Series automatically through the account's Event "
    "Series API, including paginated member events and member videos. Operators can also import "
    "a version 1 Event Series inventory JSON file as a fallback. CuePorch never writes to Vimeo."
)
DETAILS = {
    "removed locally": (
        "The saved CuePorch series was deleted locally. The source inventory is unchanged; review "
        "the deletion before creating a replacement."
    ),
    "source membership incomplete": (
        "The source inventory or Vimeo discovery marks membership incomplete. CuePorch will not "
        "create a partial series; refresh discovery or supply the full Vimeo event list."
    ),
    "event mappings needed": (
        "Map the remaining listed Vimeo events to CuePorch events in Live Events before CuePorch "
        "creates a private series."
    ),
    "ready to reconstruct": (
        "All listed events are mapped and membership is complete. CuePorch will create a private "
        "series draft on the next inventory import or discovery run."
    ),
    "destination differs": (
        "The CuePorch series was edited locally and no longer matches the saved owner inventory. "
        "Local edits are preserved."
    ),
    "mapped": "The private CuePorch series matches the saved source inventory.",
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


class _DiscoveryAbort(Exception):
    def __init__(self, phase, status):
        self.phase = phase
        self.status = status


def _failure_detail(phase, status):
    if status == 401:
        reason = (f"Vimeo rejected the account token while reading {phase} (HTTP 401). "
                  "Check the token and try again.")
    elif status == 403:
        reason = (f"Vimeo denied access to {phase} (HTTP 403). "
                  "Check the token's scopes and permissions.")
    elif status == 429:
        reason = (f"Vimeo rate-limited {phase} (HTTP 429). Wait before retrying.")
    elif status == 410:
        reason = f"Vimeo reports {phase} is no longer available (HTTP 410)."
    elif status == 404:
        reason = f"Vimeo did not expose {phase} for this account (HTTP 404)."
    elif status == 400:
        reason = f"Vimeo rejected the {phase} request (HTTP 400)."
    else:
        reason = f"Vimeo returned HTTP {status} while reading {phase}."
    return reason + " " + FALLBACK


def _unavailable(account, detail, status=None):
    return dict(state="unavailable", detail=detail, http_status=status, account=account,
                series_count=0, truncated=False, issues=[detail], document=None, series=[])


def _collect(source, path, *, fields=None, limit=None):
    """Collect a paginated collection, retaining partial items on errors.

    A 400 response to a field-restricted request retries once without fields,
    mirroring the other Vimeo API inventory readers. Source.pages enforces the
    same origin, canonical path and cycle/parameter safety checks.
    """
    attempts = [fields, None] if fields else [None]
    for requested in attempts:
        items = []
        stream = None
        try:
            stream = source.pages(path, fields=requested)
            for item in stream:
                if limit is not None and len(items) == limit:
                    return dict(items=items, truncated=True, status=200, failure=None,
                                error=None, fields=requested)
                items.append(item)
        except SourceFailure as exc:
            if exc.status == 400 and requested is not None and not items:
                continue
            return dict(items=items, truncated=False, status=exc.status, failure=exc,
                        error=None, fields=requested)
        except (ValueError, KeyError, TypeError, OSError, HTTPException) as exc:
            return dict(items=items, truncated=False, status=None, failure=None,
                        error=exc, fields=requested)
        else:
            return dict(items=items, truncated=False, status=200, failure=None,
                        error=None, fields=requested)
        finally:
            close = getattr(stream, "close", None)
            if callable(close):
                close()
    return dict(items=[], truncated=False, status=400, failure=SourceFailure(400),
                error=None, fields=None)


def _safe_relative_path(uri):
    if (not isinstance(uri, str) or len(uri) > 2048 or not uri.startswith("/")
            or uri.startswith("//")):
        return False
    if any(ch.isspace() or ord(ch) < 32 or ord(ch) == 127 or ch in "\\?#" for ch in uri):
        return False
    try:
        parts = urlsplit(uri)
    except ValueError:
        return False
    if parts.scheme or parts.netloc or parts.query or parts.fragment or parts.path != uri:
        return False
    return all(segment not in (".", "..") for segment in uri.split("/"))


def _account_bound(uri, account):
    return not uri.startswith("/users/") or uri.startswith(account + "/")


def _series_identity(uri, account):
    if not isinstance(uri, str):
        return None
    match = re.fullmatch(r"(?:/users/[0-9]+)?/event_series/([A-Za-z0-9][A-Za-z0-9_-]{0,79})", uri)
    if not match or not _account_bound(uri, account):
        return None
    return match.group(1)


def _event_identity(uri, account):
    if not isinstance(uri, str):
        return None
    match = re.fullmatch(r"(?:/users/[0-9]+)?/live_events/([0-9]{1,24})", uri)
    if not match or not _account_bound(uri, account):
        return None
    return match.group(1)


def _video_identity(uri):
    if not isinstance(uri, str):
        return None
    match = re.fullmatch(r"/videos/([0-9]{1,24})", uri)
    return match.group(1) if match else None


def _connections(item):
    metadata = item.get("metadata")
    connections = metadata.get("connections") if isinstance(metadata, dict) else None
    return connections if isinstance(connections, dict) else {}


def _connection(connections, key):
    node = connections.get(key)
    if not isinstance(node, dict):
        return None, None
    uri = node.get("uri")
    total = node.get("total")
    return (uri if isinstance(uri, str) else None,
            total if type(total) is int and total >= 0 else None)


def _event_paths(item, account, series_id, series_path):
    connections = _connections(item)
    paths = []
    total = None
    for key in ("events", "live_events"):
        uri, count = _connection(connections, key)
        if total is None and count is not None:
            total = count
        if (uri and _safe_relative_path(uri) and _account_bound(uri, account)
                and re.fullmatch(r"(?:/users/[0-9]+)?/event_series/" + re.escape(series_id)
                                 + r"/(?:events|live_events)", uri)):
            if uri not in paths:
                paths.append(uri)
    for path in (series_path + "/events", series_path + "/live_events"):
        if path not in paths:
            paths.append(path)
    return paths, total


def _video_paths(item, account, event_id):
    connections = _connections(item)
    paths = []
    total = None
    for key in ("videos", "recordings"):
        uri, count = _connection(connections, key)
        if total is None and count is not None:
            total = count
        if (uri and _safe_relative_path(uri) and _account_bound(uri, account)
                and re.fullmatch(r"(?:/users/[0-9]+)?/live_events/" + re.escape(event_id)
                                 + r"/(?:videos|recordings)", uri)):
            if uri not in paths:
                paths.append(uri)
    for path in (f"{account}/live_events/{event_id}/videos",
                 f"/live_events/{event_id}/videos"):
        if path not in paths:
            paths.append(path)
    return paths, total


def _collect_with_fallback(source, paths, *, fields, limit, phase):
    last = None
    for position, path in enumerate(paths):
        result = _collect(source, path, fields=fields, limit=limit)
        result["path"] = path
        status = result["status"] if result["failure"] is not None else None
        if status in (401, 429, 410):
            raise _DiscoveryAbort(phase, status)
        if status == 404 and position < len(paths) - 1:
            last = result
            continue
        return result
    return last


def _series_title(item):
    for key in ("name", "title"):
        value = item.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()[:128]
    return "Untitled event series"


def _series_description(item):
    value = item.get("description")
    if not isinstance(value, str):
        return None
    value = value.strip()
    return value[:5000] if value else None


def _event_title(item):
    for key in ("title", "name"):
        value = item.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()[:128]
    return "Untitled live event"


def _discover_event_videos(source, account, event_id, event_item, *, max_videos):
    video_paths, video_total = _video_paths(event_item, account, event_id)
    issues = []
    videos_result = _collect_with_fallback(
        source, video_paths, fields=VIDEO_FIELDS, limit=max_videos,
        phase="Event Series member videos")
    if videos_result["failure"] is not None:
        issues.append(f"Member videos returned HTTP {videos_result['status']}.")
    if videos_result["error"] is not None:
        issues.append("The member video listing was partial or could not be read.")
    if videos_result["truncated"]:
        issues.append(f"Vimeo returned more than {max_videos} member videos; only the first "
                      f"{max_videos} were inspected.")
    if (video_total is not None and not videos_result["truncated"]
            and videos_result["failure"] is None and videos_result["error"] is None
            and video_total != len(videos_result["items"])):
        issues.append(f"Vimeo reported {video_total} member videos but the listing returned "
                      f"{len(videos_result['items'])}.")
    video_ids = []
    seen = set()
    for video_item in videos_result["items"]:
        if not isinstance(video_item, dict):
            issues.append("Vimeo returned an unsupported member video record.")
            continue
        video_id = _video_identity(video_item.get("uri"))
        if video_id is None:
            issues.append("Vimeo returned a member video with no recognized Vimeo video ID.")
            continue
        if video_id in seen:
            issues.append(f"Vimeo returned duplicate member video {video_id}.")
            continue
        seen.add(video_id)
        video_ids.append(video_id)
    return video_ids, issues


def _discover_series(source, account, series_id, item, *, max_events, max_videos,
                     series_truncated, max_series):
    series_path = account + "/event_series/" + series_id
    title = _series_title(item)
    description = _series_description(item)
    series_issues = []
    complete = True
    if series_truncated:
        complete = False
        series_issues.append(f"Vimeo returned more than {max_series} Event Series; only the "
                             f"first {max_series} were inspected.")
    event_paths, event_total = _event_paths(item, account, series_id, series_path)
    events_result = _collect_with_fallback(
        source, event_paths, fields=EVENT_FIELDS, limit=max_events,
        phase="Event Series member events")
    if events_result["failure"] is not None:
        complete = False
        series_issues.append(f"Member events returned HTTP {events_result['status']}.")
    if events_result["error"] is not None:
        complete = False
        series_issues.append("The member event listing was partial or could not be read.")
    if events_result["truncated"]:
        complete = False
        series_issues.append(f"Vimeo returned more than {max_events} member events; only the "
                             f"first {max_events} were inspected.")
    if (event_total is not None and not events_result["truncated"]
            and events_result["failure"] is None and events_result["error"] is None
            and event_total != len(events_result["items"])):
        complete = False
        series_issues.append(f"Vimeo reported {event_total} member events but the listing "
                             f"returned {len(events_result['items'])}.")
    event_ids = []
    seen_events = set()
    event_details = []
    for event_item in events_result["items"]:
        if not isinstance(event_item, dict):
            complete = False
            series_issues.append("Vimeo returned an unsupported member event record.")
            continue
        event_id = _event_identity(event_item.get("uri"), account)
        if event_id is None:
            complete = False
            series_issues.append("Vimeo returned a member event with no recognized Vimeo event ID.")
            continue
        if event_id in seen_events:
            complete = False
            series_issues.append(f"Vimeo returned duplicate member event {event_id}.")
            continue
        seen_events.add(event_id)
        event_ids.append(event_id)
        event_title = _event_title(event_item)
        video_ids, video_issues = _discover_event_videos(
            source, account, event_id, event_item, max_videos=max_videos)
        if video_issues:
            complete = False
            for issue in video_issues:
                series_issues.append(f"Event {event_id}: {issue}")
        event_details.append(dict(source_id=event_id, title=event_title,
                                  video_ids=video_ids, issues=video_issues))
    entry = dict(source_id=series_id, title=title, event_ids=event_ids,
                 membership_complete=complete)
    if description:
        entry["description"] = description
    diagnostic = dict(source_id=series_id, title=title, membership_complete=complete,
                      event_ids=event_ids, event_count=len(event_ids),
                      video_count=sum(len(event["video_ids"]) for event in event_details),
                      issues=series_issues, events=event_details)
    return entry, diagnostic


def discover(source, account, *, max_series=MAX_SERIES, max_events=MAX_EVENTS,
             max_videos=MAX_VIDEOS):
    """Discover Event Series, member events and member video IDs from Vimeo.

    The returned document is a version 1 Event Series inventory suitable for
    capture(). Any upstream failure that prevents trusting the whole listing
    returns state "unavailable" without changing saved records, so the
    operator-supplied JSON inventory remains intact.
    """
    if not isinstance(account, str) or not ACCOUNT.fullmatch(account):
        raise ValueError("Invalid Vimeo account")
    max_series = min(max(1, max_series), 100)
    max_events = min(max(1, max_events), 100)
    max_videos = max(1, max_videos)
    series_path = account + "/event_series"
    listing = _collect(source, series_path, fields=SERIES_FIELDS, limit=max_series)
    if listing["failure"] is not None:
        return _unavailable(account, _failure_detail("Event Series", listing["status"]),
                            listing["status"])
    if listing["error"] is not None:
        detail = ("Vimeo returned an incomplete or invalid Event Series listing. Try again or "
                  "import an operator-supplied Event Series JSON inventory.")
        return _unavailable(account, detail)
    raw_series = listing["items"]
    if not raw_series:
        return dict(
            state="empty",
            detail=("Vimeo returned no Event Series for this account. Import an operator-supplied "
                    "Event Series JSON inventory if the account has series that are not exposed "
                    "through the API."),
            http_status=200, account=account, series_count=0, truncated=False, issues=[],
            document=None, series=[],
        )
    global_issues = []
    if listing["truncated"]:
        global_issues.append(f"Vimeo returned more than {max_series} Event Series; only the "
                             f"first {max_series} were inspected.")
    seen_series = set()
    parsed = []
    for item in raw_series:
        uri = item.get("uri") if isinstance(item, dict) else None
        series_id = _series_identity(uri, account)
        if series_id is None or series_id in seen_series:
            detail = ("Vimeo returned an invalid or duplicate Event Series identity. Try again or "
                      "import an operator-supplied Event Series JSON inventory.")
            return _unavailable(account, detail)
        seen_series.add(series_id)
        parsed.append((series_id, item))
    entries_list = []
    diagnostics = []
    try:
        for series_id, item in parsed:
            entry, diagnostic = _discover_series(
                source, account, series_id, item, max_events=max_events,
                max_videos=max_videos, series_truncated=bool(listing["truncated"]),
                max_series=max_series)
            entries_list.append(entry)
            diagnostics.append(diagnostic)
    except _DiscoveryAbort as stop:
        return _unavailable(account, _failure_detail(stop.phase, stop.status), stop.status)
    document = dict(version=1, account=account, series=entries_list)
    complete = sum(1 for entry in entries_list if entry["membership_complete"])
    detail = (f"Discovered {len(entries_list)} Vimeo Event Series "
              f"({complete} complete, {len(entries_list) - complete} incomplete).")
    return dict(
        state="available", detail=detail, http_status=200, account=account,
        series_count=len(entries_list), truncated=bool(listing["truncated"]),
        issues=global_issues, document=document, series=diagnostics,
    )
