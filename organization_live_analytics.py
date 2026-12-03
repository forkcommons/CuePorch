"""Owner-enrolled, aggregate-only reporting across independent CuePorch workspaces."""

from base64 import urlsafe_b64encode
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from hmac import digest
import json
import os
from urllib.parse import urlsplit
import uuid

from cryptography.fernet import Fernet, InvalidToken
from flask import abort, request
import requests

from analytics_reports import csv_download
from browser_account_security import json_mutation, private, same_origin, secure_site
import event_api
from library_analytics import bounds, source_origin
from library_registration import csv_cell
from team_accounts import note


SCHEMA = """
CREATE TABLE IF NOT EXISTS organization_reporting_workspace(
    id TEXT PRIMARY KEY, name TEXT NOT NULL, origin TEXT NOT NULL UNIQUE,
    grant BLOB NOT NULL, revision TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS live_playback_reporting_occurrence ON live_playback(opens, phase);
"""
AGGREGATE_SCOPE = "analytics_share"
ORGANIZATION_SCOPE = "organization_analytics"
WORKSPACE_REPORT = "/api/v1/live-analytics/workspace"
ORGANIZATION_REPORT = "/api/v1/live-analytics/organization"
ROSTER = "/api/operator/live-api/reporting-workspaces"
PHASES = ("live", "replay")
COUNTS = ("loads", "plays", "watched_ms")
MAX_WORKSPACES = 32
MAX_RESPONSE = 16_384


def exact_https_origin(value):
    if not isinstance(value, str) or len(value) > 512 or any(
        char.isspace() or ord(char) < 32 or char in "\\%@" for char in value
    ):
        return None
    try:
        url = urlsplit(value)
        if url.scheme != "https" or url.path not in ("", "/") or url.port == 0 or url.query or url.fragment:
            return None
        origin = source_origin(value)
        return origin if origin.startswith("https://") else None
    except ValueError:
        return None


def approved_origins():
    return {canonical for value in os.getenv("CUEPORCH_ORGANIZATION_REPORT_ORIGINS", "").split()
            if (canonical := exact_https_origin(value))}


def dates():
    first, last, start, end = bounds()
    if (last - first).days >= 366:
        abort(400, "Select a reporting range of up to 366 days.")
    return {"from": first.isoformat(), "to": last.isoformat()}, start, end


def empty_metrics():
    return {phase: dict.fromkeys(COUNTS, 0) for phase in PHASES}


def workspace_metrics(con, start, end):
    totals = empty_metrics()
    for row in con.execute("""SELECT p.phase, COUNT(*) AS loads, SUM(p.played) AS plays,
            SUM(p.watched) AS watched_ms FROM live_playback p JOIN live_event e ON e.id=p.event
            WHERE p.opens>=? AND p.opens<? AND p.phase IN ('live','replay') GROUP BY p.phase""", (start, end)):
        totals[row["phase"]] = {key: row[key] for key in COUNTS}
    return totals


def fetch_workspace(origin, token, period):
    """Call only the enrolled aggregate endpoint, with no redirects or stale fallback."""
    if origin not in approved_origins():
        return "origin_disabled", None
    headers = {"Authorization": "Bearer " + token, "Accept": "application/json"}
    try:
        with requests.Session() as session:
            # Keep the normal TLS trust bundle (including REQUESTS_CA_BUNDLE),
            # but bypass proxy environment variables and implicit netrc auth.
            verify = os.getenv("REQUESTS_CA_BUNDLE") or True
            session.trust_env = False
            with session.get(origin + WORKSPACE_REPORT, params=period, headers=headers, timeout=(2, 3),
                             allow_redirects=False, stream=True, verify=verify) as response:
                if response.status_code in (401, 403):
                    return "grant_refused", None
                if response.status_code != 200:
                    return "unavailable", None
                body = bytearray()
                for chunk in response.iter_content(4096):
                    body.extend(chunk)
                    if len(body) > MAX_RESPONSE:
                        return "unavailable", None
        result = json.loads(body)
        if any(result[name] != value for name, value in period.items()):
            return "unavailable", None
        metrics = result["metrics"]
        allowed = empty_metrics()
        for phase in PHASES:
            for key in COUNTS:
                count = metrics[phase][key]
                if type(count) is not int or not 0 <= count < 2**63:
                    return "unavailable", None
                allowed[phase][key] = count
        return "ready", allowed
    except (requests.RequestException, KeyError, ValueError, TypeError):
        return "unavailable", None


def describe(row):
    return {key: row[key] for key in ("id", "name", "origin", "revision")}


def register(app, tx, origin, owner, staff, signing_key):
    cipher = Fernet(urlsafe_b64encode(digest(signing_key.encode(), b"CuePorch organization reporting", "sha256")))

    def scoped(path, scope, view):
        app.add_url_rule(path, scope, event_api.guarded(tx, origin, view, {"GET": scope}), methods=["GET"])

    def source_report():
        period, start, end = dates()
        with tx() as con:
            return period | {"metrics": workspace_metrics(con, start, end)}

    scoped(WORKSPACE_REPORT, AGGREGATE_SCOPE, source_report)

    @app.get("/api/team/analytics/events")
    def workspace_events_report():
        same_origin(secure_site(origin))
        staff()
        period, start, end = dates()
        events = {}
        with tx() as con:
            rows = con.execute("""SELECT e.id, json_extract(e.settings, '$.title') AS title,
                    p.phase, COUNT(*) AS loads, SUM(p.played) AS plays, SUM(p.watched) AS watched_ms
                FROM live_playback p JOIN live_event e ON e.id=p.event
                WHERE p.opens>=? AND p.opens<? AND p.phase IN ('live','replay')
                GROUP BY e.id,p.phase ORDER BY title COLLATE NOCASE,e.id""", (start, end))
            for row in rows:
                if row["id"] not in events:
                    events[row["id"]] = dict(id=row["id"], title=row["title"], metrics=empty_metrics())
                events[row["id"]]["metrics"][row["phase"]] = {key: row[key] for key in COUNTS}
        if request.args.get("format") == "csv":
            return private(csv_download("team-live-events", ("from", "to", "event", "phase", *COUNTS), (
                (period["from"], period["to"], csv_cell(row["title"]), phase,
                 *(row["metrics"][phase][key] for key in COUNTS))
                for row in events.values() for phase in PHASES
            )))
        return private(period | {"events": list(events.values())})

    @app.get("/api/team/analytics/occurrences")
    def workspace_occurrences_report():
        same_origin(secure_site(origin))
        staff()
        period, start, end = dates()
        occurrences = {}
        with tx() as con:
            rows = con.execute("""SELECT e.id, json_extract(e.settings, '$.title') AS title,
                    p.opens, p.phase, COUNT(*) AS loads, SUM(p.played) AS plays, SUM(p.watched) AS watched_ms
                FROM live_playback p JOIN live_event e ON e.id=p.event
                WHERE p.opens>=? AND p.opens<? AND p.phase IN ('live','replay')
                GROUP BY e.id,p.opens,p.phase ORDER BY p.opens DESC,title COLLATE NOCASE,e.id""",
                (start, end))
            for row in rows:
                key = (row["id"], row["opens"])
                if key not in occurrences:
                    occurrences[key] = dict(
                        id=row["id"], title=row["title"], opens=row["opens"],
                        starts=datetime.fromtimestamp(row["opens"], timezone.utc).isoformat(),
                        state="measured", metrics=empty_metrics())
                occurrences[key]["metrics"][row["phase"]] = {name: row[name] for name in COUNTS}
        if request.args.get("format") == "csv":
            return private(csv_download("team-live-occurrences",
                ("from", "to", "event", "occurrence_utc", "phase", "state", *COUNTS), (
                    (period["from"], period["to"], csv_cell(row["title"]), row["starts"], phase, row["state"],
                     *(row["metrics"][phase][name] for name in COUNTS))
                    for row in occurrences.values() for phase in PHASES
                )))
        return private(period | {"occurrences": list(occurrences.values())})

    def source(row, period):
        try:
            address, token = json.loads(cipher.decrypt(row["grant"]))
            if address != row["origin"]:
                return "grant_refused", None
        except (InvalidToken, ValueError):
            return "grant_refused", None
        return fetch_workspace(address, token, period)

    def combined_report():
        period, start, end = dates()
        with tx() as con:
            local = workspace_metrics(con, start, end)
            roster = con.execute("SELECT * FROM organization_reporting_workspace ORDER BY name COLLATE NOCASE,id").fetchall()
        if roster:
            with ThreadPoolExecutor(max_workers=min(8, len(roster))) as pool:
                results = list(pool.map(lambda row: source(row, period), roster))
        else:
            results = []
        with tx() as con:
            revisions = dict(con.execute("SELECT id,revision FROM organization_reporting_workspace"))
        included = [dict(id=None, name="This workspace", state="ready", metrics=local)]
        for row, (state, metrics) in zip(roster, results):
            if revisions.get(row["id"]) != row["revision"]:
                state, metrics = "enrollment_changed", None
            included.append(dict(id=row["id"], name=row["name"], state=state, metrics=metrics))
        complete = all(row["metrics"] is not None for row in included) and revisions.keys() == {row["id"] for row in roster}
        totals = empty_metrics()
        for row in included:
            if row["metrics"] is not None:
                for phase in PHASES:
                    for key in COUNTS:
                        totals[phase][key] += row["metrics"][phase][key]
        if request.args.get("format") == "csv":
            groups = [dict(name="Organization", state="complete" if complete else "partial", metrics=totals), *included]
            return csv_download("organization-live-analytics", ("from", "to", "workspace", "state", "phase", *COUNTS), (
                (period["from"], period["to"], csv_cell(row["name"]), row["state"], phase,
                 *(row["metrics"][phase][key] if row["metrics"] else "" for key in COUNTS))
                for row in groups for phase in PHASES
            ))
        return period | {"complete": complete, "totals": totals, "workspaces": included}

    scoped(ORGANIZATION_REPORT, ORGANIZATION_SCOPE, combined_report)

    @app.get(ROSTER + "/report")
    @app.get("/api/team/analytics/organization")
    def owner_live_report():
        same_origin(secure_site(origin))
        owner()
        return private(combined_report())

    @app.route(ROSTER, methods=("GET", "POST"))
    @app.route(ROSTER + "/<uuid:uid>", methods=("PUT", "DELETE"))
    def reporting_workspaces(uid=None):
        secure = secure_site(origin)
        actor = owner()
        if request.method in ("GET", "HEAD"):
            with tx() as con:
                rows = con.execute("""SELECT id,name,origin,revision FROM organization_reporting_workspace
                    ORDER BY name COLLATE NOCASE,id""").fetchall()
                return private(dict(workspaces=[describe(row) for row in rows]))
        body = json_mutation(secure, "X-CuePorch-Team")
        if request.method == "DELETE":
            with tx() as con:
                changed = con.execute("DELETE FROM organization_reporting_workspace WHERE id=? AND revision=?",
                                      (str(uid), body.get("revision"))).rowcount
                if not changed:
                    abort(409, "Reload the reporting workspace roster before removing this entry.")
                note(con, actor, "organization_reporting_workspace_removed", str(uid))
            return private("", 204)
        name, address, token = body.get("name"), exact_https_origin(body.get("origin")), body.get("token")
        if (not isinstance(name, str) or not 1 <= len(name.strip()) <= 80
                or any(ord(char) < 32 or ord(char) == 127 for char in name)
                or not isinstance(token, str) or not event_api.CREDENTIAL.fullmatch("Bearer " + token)):
            abort(422, "Enter a workspace name and a current aggregate sharing token.")
        if address not in approved_origins() or address in (origin, source_origin(request.host_url)):
            abort(422, "Choose an approved destination workspace HTTPS origin.")
        if uid is not None:
            with tx() as con:
                enrolled = con.execute("SELECT origin,revision FROM organization_reporting_workspace WHERE id=?",
                                       (str(uid),)).fetchone()
                if not enrolled or enrolled["revision"] != body.get("revision") or enrolled["origin"] != address:
                    abort(409, "Reload the roster. Remove and re-enroll a workspace to change its origin.")
        period, _, _ = dates()
        state, _ = fetch_workspace(address, token, period)
        if state == "grant_refused":
            abort(403, "The source workspace declined this aggregate sharing grant.")
        if state != "ready":
            abort(502, "The source workspace did not return a valid aggregate report.")
        name = name.strip()
        row_id, revision = str(uid or uuid.uuid4()), uuid.uuid4().hex
        encrypted = cipher.encrypt(json.dumps([address, token]).encode())
        with tx() as con:
            if uid is None:
                count = con.execute("SELECT count(*) FROM organization_reporting_workspace").fetchone()[0]
                if count >= MAX_WORKSPACES:
                    abort(409, f"This reporting workspace supports up to {MAX_WORKSPACES} enrolled sources.")
                if con.execute("SELECT 1 FROM organization_reporting_workspace WHERE origin=?", (address,)).fetchone():
                    abort(409, "This workspace is already enrolled. Replace its grant to continue.")
                con.execute("INSERT INTO organization_reporting_workspace VALUES(?,?,?,?,?)",
                            (row_id, name, address, encrypted, revision))
            else:
                changed = con.execute("""UPDATE organization_reporting_workspace SET name=?,grant=?,revision=?
                    WHERE id=? AND revision=?""", (name, encrypted, revision, row_id, body.get("revision"))).rowcount
                if not changed:
                    abort(409, "The workspace enrollment changed. Reload the roster.")
            note(con, actor, "organization_reporting_workspace_saved", row_id, name)
        return private(dict(id=row_id, name=name, origin=address, revision=revision), 200 if uid else 201)
