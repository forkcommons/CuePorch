"""Operator-managed landing pages for programs of related live events."""

from copy import deepcopy
from datetime import datetime, timedelta, timezone
import json
import os
import uuid
from urllib.parse import urlencode
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from flask import abort, make_response, redirect, render_template, request, url_for
from itsdangerous import BadSignature, URLSafeTimedSerializer
from werkzeug.security import check_password_hash, generate_password_hash

import event_schedule
import event_settings
import event_series_collections
import event_series_hosts
import event_series_locale
import event_series_presentation
import event_series_team_access
import library_events
from library_folders import visible_folders
import library_privacy
import network_runtime
import public_search_metadata
import safe_json
from browser_account_security import private, secure_site, workspace_session
from library_analytics import source_origin
from library_interactivity import text_field
from team_accounts import current as current_team_member
from team_accounts import current_digest as current_team_digest

SCHEMA = """
CREATE TABLE IF NOT EXISTS live_series_page (
    id TEXT PRIMARY KEY,
    slug TEXT NOT NULL UNIQUE,
    revision TEXT NOT NULL,
    settings TEXT NOT NULL,
    publication TEXT,
    created TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS live_series_access (
    series TEXT PRIMARY KEY,
    password_hash TEXT NOT NULL
);
""" + event_series_team_access.SCHEMA + "\n" + event_series_collections.SCHEMA

DEFAULTS = dict(
    title="Untitled event series",
    description="",
    visibility="private",
    custom_host="",
    upcoming_mode="all",
    localization=event_series_locale.DEFAULTS,
    events=[],
    hidden_recordings=[],
    presentation=event_series_presentation.DEFAULTS,
)

VISIBILITIES = ("private", "public", "team", "password")
UPCOMING_MODES = ("all", "next", "grouped")


def decode_localization(raw):
    localization = deepcopy(event_series_locale.DEFAULTS)
    if not isinstance(raw, dict):
        return localization
    base = raw.get("base")
    if isinstance(base, str) and base in event_series_locale.LANGUAGES:
        localization["base"] = base
    translations = raw.get("translations")
    if not isinstance(translations, dict):
        return localization
    for language, entry in translations.items():
        if len(localization["translations"]) >= 6:
            break
        if (not isinstance(language, str) or language not in event_series_locale.LANGUAGES
                or language == localization["base"] or not isinstance(entry, dict)):
            continue
        published = entry.get("published", False)
        if type(published) is not bool:
            published = False
        item = {"published": published}
        for key, limit in (("title", 128), ("description", 5000),
                           ("date_label", 100), ("timezone_label", 100)):
            value = entry.get(key, "")
            item[key] = value if isinstance(value, str) and len(value.strip()) <= limit else ""
        content = {}
        raw_content = entry.get("content")
        if isinstance(raw_content, dict):
            for group, (_, _, limit) in event_series_locale.CONTENT_FIELDS.items():
                rows = raw_content.get(group)
                if not isinstance(rows, list):
                    continue
                cleaned = []
                for row in rows:
                    if (isinstance(row, dict) and set(row) == {"source", "text"}
                            and isinstance(row["source"], str) and isinstance(row["text"], str)
                            and 0 < len(row["source"].strip()) <= limit
                            and len(row["text"].strip()) <= limit):
                        if row["text"].strip():
                            cleaned.append({"source": row["source"].strip(), "text": row["text"].strip()})
                if cleaned:
                    content[group] = cleaned
        item["content"] = content
        localization["translations"][language] = item
    return localization


def decode_presentation_settings(raw):
    presentation = deepcopy(event_series_presentation.DEFAULTS)
    if not isinstance(raw, dict):
        return presentation
    blocks = raw.get("blocks")
    if (isinstance(blocks, list)
            and all(isinstance(block, str) and block in event_series_presentation.BLOCKS for block in blocks)
            and len(set(blocks)) == len(blocks)):
        presentation["blocks"] = list(blocks)
    accent = raw.get("accent")
    if (isinstance(accent, str) and len(accent) == 7 and accent[0] == "#"
            and all(char in "0123456789abcdefABCDEF" for char in accent[1:])):
        presentation["accent"] = accent.lower()
    if type(raw.get("dark")) is bool:
        presentation["dark"] = raw["dark"]
    for key in ("logo", "hero_image"):
        value = raw.get(key)
        if value is None or isinstance(value, str):
            presentation[key] = value
    for key, limit in (("date_label", 100), ("timezone_label", 100)):
        value = raw.get(key)
        if isinstance(value, str) and len(value.strip()) <= limit:
            presentation[key] = value.strip()
    navigation = raw.get("navigation")
    if isinstance(navigation, list):
        presentation["navigation"] = [
            {"label": item["label"].strip(), "href": item["href"]}
            for item in navigation
            if isinstance(item, dict) and set(item) == {"label", "href"}
            and isinstance(item["label"], str) and isinstance(item["href"], str)
            and item["label"].strip()
        ]
    faq = raw.get("faq")
    if isinstance(faq, list):
        presentation["faq"] = [
            {"question": item["question"].strip(), "answer": item["answer"].strip()}
            for item in faq[:20]
            if isinstance(item, dict) and set(item) == {"question", "answer"}
            and isinstance(item["question"], str) and isinstance(item["answer"], str)
            and item["question"].strip() and item["answer"].strip()
        ]
    return presentation


def decode_settings(raw):
    settings = deepcopy(DEFAULTS)
    saved = safe_json.loads(raw)
    if not isinstance(saved, dict):
        return settings
    title = saved.get("title")
    if isinstance(title, str) and len(title) <= 128:
        settings["title"] = title
    description = saved.get("description")
    if isinstance(description, str) and len(description) <= 5000:
        settings["description"] = description
    if saved.get("visibility") in VISIBILITIES:
        settings["visibility"] = saved["visibility"]
    custom_host = saved.get("custom_host")
    if isinstance(custom_host, str) and len(custom_host) <= 253:
        settings["custom_host"] = custom_host
    if saved.get("upcoming_mode") in UPCOMING_MODES:
        settings["upcoming_mode"] = saved["upcoming_mode"]
    events = saved.get("events")
    if isinstance(events, list):
        settings["events"] = list(dict.fromkeys(item for item in events if isinstance(item, str)))
    hidden = saved.get("hidden_recordings")
    if isinstance(hidden, list):
        settings["hidden_recordings"] = [
            {"event": item["event"], "opens": item["opens"]}
            for item in hidden
            if isinstance(item, dict) and set(item) == {"event", "opens"}
            and isinstance(item.get("event"), str) and type(item.get("opens")) is int
        ]
    settings["localization"] = decode_localization(saved.get("localization"))
    settings["presentation"] = decode_presentation_settings(saved.get("presentation"))
    return settings


def password_hash(con, uid):
    row = con.execute(
        "SELECT password_hash FROM live_series_access WHERE series=?", (uid,)
    ).fetchone()
    return row["password_hash"] if row else None


def requested_password(body, values, previous=None):
    password = body.get("view_password", "")
    if not isinstance(password, str) or len(password) > 256:
        abort(422, "Enter a password of up to 256 characters.")
    if not password.strip():
        password = ""
    if values["visibility"] != "password":
        return None
    if not (password or previous):
        abort(422, "Enter a password for series viewers.")
    if password and (not previous or not check_password_hash(previous, password)):
        return generate_password_hash(password)
    return previous


def store_password(con, uid, digest):
    if digest:
        con.execute(
            "INSERT OR REPLACE INTO live_series_access(series,password_hash) VALUES(?,?)",
            (uid, digest),
        )
    else:
        con.execute("DELETE FROM live_series_access WHERE series=?", (uid,))


def series_row(con, value, by_slug=False):
    field = "slug" if by_slug else "id"
    row = con.execute(f"SELECT * FROM live_series_page WHERE {field}=?", (value,)).fetchone()
    if not row:
        abort(404)
    return row


def series_status(con, row, settings):
    if settings["visibility"] == "private" or not row["publication"]:
        return "private"
    status = con.execute(
        "SELECT status FROM action WHERE id=?", (row["publication"],)
    ).fetchone()
    return status["status"] if status else "private"


def hidden_recording_refs(con, submitted, selected, previous):
    if not isinstance(submitted, list):
        abort(422, "Select valid hidden recordings.")
    limit = 2 ** 53
    selected_set = set(selected)
    prior = set()
    for item in (previous or []):
        if (isinstance(item, dict) and set(item) == {"event", "opens"}
                and isinstance(item.get("event"), str)
                and isinstance(item.get("opens"), int)
                and not isinstance(item.get("opens"), bool)):
            prior.add((item["event"], item["opens"]))
    known = set()
    if selected_set:
        marks = ",".join("?" * len(selected_set))
        rows = con.execute(
            f"SELECT event, opens FROM live_occurrence "
            f"WHERE delivery='replay' AND event IN ({marks})",
            tuple(selected_set),
        ).fetchall()
        known = {(r["event"], r["opens"]) for r in rows}
    result = set()
    for item in submitted:
        if (not isinstance(item, dict) or set(item) != {"event", "opens"}
                or not isinstance(item.get("event"), str)
                or not isinstance(item.get("opens"), int)
                or isinstance(item.get("opens"), bool)
                or item["opens"] <= -limit or item["opens"] >= limit):
            abort(422, "Select valid hidden recordings.")
        ref = (item["event"], item["opens"])
        if ref[0] not in selected_set:
            abort(422, "Hidden recordings must reference selected events.")
        if ref not in prior and ref not in known:
            abort(422, "Hidden recordings must reference replay recordings.")
        result.add(ref)
    return [dict(event=e, opens=o) for e, o in sorted(result)]


def create_private_draft(con, **settings):
    uid = uuid.uuid4().hex
    con.execute("INSERT INTO live_series_page VALUES(?,?,?,?,NULL,?)",
                (uid, uid, uuid.uuid4().hex, json.dumps(DEFAULTS | settings), datetime.now(timezone.utc).isoformat()))
    return series_row(con, uid)


def write_series(con, row, slug, values, action):
    """Persist a new live_series_page revision: supersede the prior publication,
    mint a fresh publication action for non-private visibility, write the new
    slug/revision/settings/publication, and return the refreshed row."""
    uid = row["id"]
    library_events.supersede_publication(con, row["publication"])
    publication = None
    if values["visibility"] != "private":
        new_action_id = f"live-series-{uid}-{uuid.uuid4().hex}"
        action(
            con,
            new_action_id,
            "publication",
            dict(title=values["title"], series=uid, visibility=values["visibility"]),
        )
        publication = new_action_id
    new_revision = uuid.uuid4().hex
    con.execute(
        "UPDATE live_series_page SET slug=?, revision=?, settings=?, publication=? WHERE id=?",
        (slug, new_revision, json.dumps(values), publication, row["id"]),
    )
    return series_row(con, uid)


def save_translation(con, row, settings, language, translated, action):
    prior = settings.get("localization", event_series_locale.DEFAULTS)
    translations = prior["translations"] | {language: translated | {"published": True}}
    localized = event_series_locale.validate(dict(base=prior["base"], translations=translations), prior)
    return write_series(con, row, row["slug"], settings | dict(localization=localized), action)


def validate(con, body, prior, allowed_hosts):
    if not isinstance(body, dict) or set(body) - set(DEFAULTS):
        abort(422, "Invalid event series settings.")
    title = text_field(body.get("title", DEFAULTS["title"]), "a title", 128, required=True)
    description = text_field(body.get("description", DEFAULTS["description"]), "a description", 5000)
    visibility = body.get("visibility", DEFAULTS["visibility"])
    if visibility not in VISIBILITIES:
        abort(422, "Choose private draft, public, team only, or password protected.")
    previous_host = prior["custom_host"] if prior["custom_host"] in allowed_hosts else ""
    custom_host = event_series_hosts.requested_host(
        body.get("custom_host", previous_host), allowed_hosts
    )
    events = body.get("events", DEFAULTS["events"])
    if not isinstance(events, list) or any(not isinstance(item, str) for item in events):
        abort(422, "Select valid events.")
    events = list(dict.fromkeys(events))
    if events:
        marks = ",".join("?" * len(events))
        known = {item["id"] for item in con.execute(
            f"SELECT id FROM live_event WHERE id IN ({marks})", events
        ).fetchall()}
        if known != set(events):
            abort(422, "Select known events.")
    prior_hidden = prior["hidden_recordings"]
    if "hidden_recordings" not in body:
        requested_hidden = [h for h in prior_hidden if h["event"] in events]
    else:
        requested_hidden = body["hidden_recordings"]
    hidden_recordings = hidden_recording_refs(con, requested_hidden, events, prior_hidden)

    upcoming_mode = body.get("upcoming_mode", prior["upcoming_mode"])
    if upcoming_mode not in UPCOMING_MODES:
        abort(422, "Choose all dates, next date per event, or dates grouped by event.")
    presentation = event_series_presentation.validate(
        con, body.get("presentation", prior["presentation"])
    )
    localization = event_series_locale.validate(
        body.get("localization", prior["localization"]), prior["localization"]
    )
    return dict(
        title=title,
        description=description,
        visibility=visibility,
        custom_host=custom_host,
        upcoming_mode=upcoming_mode,
        localization=localization,
        events=events,
        hidden_recordings=hidden_recordings,
        presentation=presentation,
    )


def choice_list(con):
    items = []
    for row in con.execute("SELECT id, settings FROM live_event ORDER BY id").fetchall():
        settings = event_settings.decode(row["settings"])
        if settings is None:
            continue
        items.append(dict(id=row["id"], title=settings["title"], visibility=settings["visibility"]))
    items.sort(key=lambda item: (item["title"], item["id"]))
    return items


def replay_choices(con):
    items = []
    rows = con.execute(
        "SELECT e.id, e.settings, o.opens "
        "FROM live_occurrence o JOIN live_event e ON e.id=o.event "
        "WHERE o.delivery='replay' "
        "ORDER BY o.opens DESC, e.id"
    ).fetchall()
    for row in rows:
        settings = event_settings.decode(row["settings"])
        if settings is None or not isinstance(settings.get("schedule"), dict):
            continue
        try:
            tz = ZoneInfo(settings["schedule"]["timezone"])
        except (TypeError, ValueError, KeyError, ZoneInfoNotFoundError):
            continue
        opens = row["opens"]
        items.append(dict(
            event=row["id"],
            opens=opens,
            title=settings.get("title") or row["id"],
            label=datetime.fromtimestamp(opens, tz).strftime("%Y-%m-%d %H:%M %Z"),
        ))
    return items


def read_alias(con, hostname):
    if not hostname:
        abort(404)
    for row in con.execute("SELECT * FROM live_series_page"):
        if decode_settings(row["settings"])["custom_host"] == hostname:
            return row
    abort(404)


def require_unique_host(con, uid, custom_host):
    if not custom_host:
        return
    for row in con.execute("SELECT id,settings FROM live_series_page WHERE id<>?", (uid,)):
        if decode_settings(row["settings"])["custom_host"] == custom_host:
            abort(409)


def watch_url(row, settings, status, allowed_hosts):
    if status != "eligible":
        return None
    host = settings.get("custom_host") if settings else None
    visibility = settings.get("visibility") if settings else None
    if host and host in allowed_hosts and visibility in ("public", "password", "team"):
        return f"https://{host}/"
    return url_for("event_series_view", slug=row["slug"])


def summary(con, row, allowed_hosts):
    settings = decode_settings(row["settings"])
    status = series_status(con, row, settings)
    return dict(
        id=row["id"],
        slug=row["slug"],
        revision=row["revision"],
        settings=settings,
        publication=status,
        has_password=bool(password_hash(con, row["id"])),
        collection=event_series_collections.active_folder(con, row["id"]),
        created=row["created"],
        watch=watch_url(row, settings, status, allowed_hosts),
    )


def page_events(con, settings, preview=False, audience="public", link_origin=""):
    now = datetime.now(timezone.utc)
    horizon = now + timedelta(days=366)
    upcoming, recordings = [], []
    ids = settings.get("events") or []
    if not ids:
        return dict(
            upcoming=[], next_upcoming=[], upcoming_groups=[], recordings=[]
        )
    hidden = {(h["event"], h["opens"]) for h in settings["hidden_recordings"]}
    marks = ",".join("?" * len(ids))
    rows = con.execute(
        f"SELECT * FROM live_event WHERE id IN ({marks})", tuple(ids)
    ).fetchall()
    for row in rows:
        event = event_settings.decode(row["settings"])
        if event is None or not isinstance(event.get("schedule"), dict):
            continue
        mode = event["visibility"]
        visible = library_events.publication(con, row, event)
        can_link = (
            visible == "eligible" and (mode == "public" or (mode == "password" and audience == "password"))
        ) or (mode == "private" and audience == "team")
        if not preview and not can_link:
            continue
        tzname = event["schedule"]["timezone"]
        zone = ZoneInfo(tzname)
        title = event.get("title") or row["slug"]
        deliveries = {
            r["opens"]: r["delivery"]
            for r in con.execute(
                "SELECT opens, delivery FROM live_occurrence WHERE event=?",
                (row["id"],),
            ).fetchall()
        }
        for occ in event_schedule.occurrences(event["schedule"], now, horizon):
            delivery = deliveries.get(occ["id"], "scheduled")
            if delivery in ("withdrawing", "withdrawn", "replay"):
                continue
            href = (
                library_events.viewer_url(row, event, False, opens=occ["id"]) if can_link else None
            )
            upcoming.append(dict(
                slug=row["slug"], title=title, href=link_origin + href if href else None,
                opens=occ["id"],
                timezone=tzname,
                label=occ["local"].replace("T", " ") + " " + tzname,
            ))
        for opens in sorted(
            (o for o, d in deliveries.items() if d == "replay" and (row["id"], o) not in hidden),
            reverse=True,
        ):
            href = (
                library_events.viewer_url(row, event, False, opens=opens) if can_link else None
            )
            local = datetime.fromtimestamp(opens, timezone.utc).astimezone(zone)
            recordings.append(dict(
                slug=row["slug"], title=title, href=link_origin + href if href else None, opens=opens,
                timezone=tzname,
                label=local.strftime("%Y-%m-%d %H:%M %Z"),
            ))
    upcoming.sort(key=lambda x: (x["opens"], x["title"], x["slug"]))
    next_upcoming, seen, groups = [], set(), {}
    for item in upcoming:
        if item["slug"] not in seen:
            seen.add(item["slug"])
            next_upcoming.append(item)
        groups.setdefault(item["slug"], {"title": item["title"], "items": []})["items"].append(item)
    recordings.sort(key=lambda x: (-x["opens"], x["title"], x["slug"]))
    return dict(
        upcoming=upcoming,
        next_upcoming=next_upcoming,
        upcoming_groups=list(groups.values()),
        recordings=recordings,
    )


def register(app, tx, staff, action, signing_key, enforce_sharing, team_origin):
    preview_serializer = URLSafeTimedSerializer(
        signing_key, salt="cueporch-event-series-preview"
    )
    series_passwords = URLSafeTimedSerializer(signing_key, salt="cueporch-event-series-access")
    team_challenges = URLSafeTimedSerializer(signing_key, salt="cueporch-event-series-team")
    allowed_hosts = event_series_hosts.configured_hosts(
        team_origin, os.environ.get("CUEPORCH_EVENT_SERIES_HOSTS", "")
    )
    event_series_hosts.guard(app, allowed_hosts, lambda: event_series_view(None))

    @app.get("/operator/event-series")
    def event_series_editor():
        return render_template(
            "event_series_editor.html", languages=event_series_locale.LANGUAGES,
            allowed_hosts=allowed_hosts,
        )

    @app.route("/api/event-series", methods=["GET", "POST"])
    def all_event_series():
        staff()
        with tx() as con:
            if request.method == "GET":
                return dict(
                    series=[summary(con, row, allowed_hosts)
                            for row in con.execute("SELECT * FROM live_series_page ORDER BY created DESC")],
                    events=choice_list(con),
                    recordings=replay_choices(con),
                    collections=visible_folders(con),
                )
            row = create_private_draft(con)
            body = request.get_json(silent=True)
            folder = body.get("folder") if isinstance(body, dict) else None
            event_series_collections.set_folder(con, row["id"], folder)
            return summary(con, row, allowed_hosts), 201

    @app.put("/api/event-series/<uid>/collection")
    def event_series_collection(uid):
        staff()
        with tx() as con:
            row = series_row(con, uid)
            body = request.get_json(silent=True)
            if not isinstance(body, dict) or set(body) != {"folder"}:
                abort(400)
            folder = body["folder"]
            if folder is not None and not isinstance(folder, str):
                abort(400)
            event_series_collections.set_folder(con, uid, folder)
            return summary(con, row, allowed_hosts)

    @app.post("/api/event-series/<uid>/preview")
    def preview_event_series(uid):
        staff()
        with tx() as con:
            row = series_row(con, uid)
            ticket = preview_serializer.dumps([uid, row["revision"], "operator"])
            return {"preview": url_for("event_series_view", slug=row["slug"], preview=ticket)}

    @app.route("/api/event-series/<uid>", methods=["GET", "PUT", "DELETE"])
    def event_series_item(uid):
        staff()
        with tx() as con:
            row = series_row(con, uid)
            if request.method == "GET":
                return summary(con, row, allowed_hosts)
            request.max_content_length = 512 * 1024
            body = request.get_json(silent=True)
            if not isinstance(body, dict) or body.get("revision") != row["revision"]:
                abort(409)
            if request.method == "DELETE":
                library_events.supersede_publication(con, row["publication"])
                store_password(con, uid, None)
                event_series_collections.set_folder(con, uid, None)
                con.execute("DELETE FROM live_series_page WHERE id=?", (row["id"],))
                return ("", 204)
            prior = decode_settings(row["settings"])
            values = validate(con, body.get("settings"), prior, allowed_hosts)
            require_unique_host(con, uid, values["custom_host"])
            previous_digest = password_hash(con, uid)
            digest = requested_password(body, values, previous_digest)
            folder = event_series_collections.active_folder(con, uid)
            enforce_sharing(
                con,
                folder=folder,
                settings=dict(
                    visibility=("private" if values["visibility"] == "team" else values["visibility"]),
                    embed="disabled",
                    domains=[],
                ),
                prior=dict(
                    visibility=("private" if prior.get("visibility") == "team" else prior.get("visibility")),
                    embed="disabled",
                    domains=[],
                ),
            )
            new_slug = body.get("slug")
            if not isinstance(new_slug, str) or not library_events.SLUG.fullmatch(new_slug):
                abort(400)
            clash = con.execute(
                "SELECT 1 FROM live_series_page WHERE slug=? AND id<>?",
                (new_slug, row["id"]),
            ).fetchone()
            if clash is not None:
                abort(409)
            if values == prior and new_slug == row["slug"] and digest == previous_digest:
                return summary(con, row, allowed_hosts)
            updated = write_series(con, row, new_slug, values, action)
            store_password(con, uid, digest)
            return summary(con, updated, allowed_hosts)

    @app.get("/team/event-series/connect")
    def event_series_team_connect():
        if source_origin("https://" + request.host) != team_origin or not secure_site(team_origin):
            abort(404)
        access = event_series_team_access
        value = request.args.get("challenge", "")
        scope = access.read_challenge(team_challenges, value)
        alias, uid, revision, _binding_digest = scope
        if alias not in allowed_hosts:
            abort(404)

        with tx() as con:
            row = read_alias(con, alias)
            settings = decode_settings(row["settings"])
            if (
                series_status(con, row, settings) != "eligible"
                or settings["visibility"] != "team"
                or row["id"] != uid
                or row["revision"] != revision
            ):
                abort(404)
            digest = workspace_session("team", True)
            code = access.issue(con, digest, scope) if current_team_digest(con, digest) else None

        if code is None:
            response = private(redirect(url_for("team_sign_in_page"), code=303))
            response.headers["Referrer-Policy"] = "no-referrer"
            response.set_cookie(
                access.CONTINUE_COOKIE,
                value,
                max_age=access.CHALLENGE_TTL,
                secure=True,
                httponly=True,
                samesite="Lax",
                path="/",
            )
            return response

        response = private(render_template(
            "event_series_team_continue.html",
            language="en",
            action_url=f"https://{alias}/",
            code=code,
        ))
        response.headers["Referrer-Policy"] = "origin"
        response.headers["Content-Security-Policy"] = f"frame-ancestors 'none'; form-action https://{alias}"
        response.delete_cookie(access.CONTINUE_COOKIE, path="/", secure=True, httponly=True, samesite="Lax")
        return response

    @app.route("/event-series/<slug>", methods=["GET", "POST"])
    def event_series_view(slug):
        ticket = None
        alias = event_series_hosts.current_host(allowed_hosts) if slug is None else None
        if slug is None and alias is None:
            abort(404)
        with tx() as con:
            row = read_alias(con, alias) if alias else series_row(con, slug, by_slug=True)
            settings = decode_settings(row["settings"])
            token = request.args.get("preview")
            if alias and token is not None:
                abort(404)
            internal = False

            if token is not None:
                try:
                    internal = preview_serializer.loads(token, max_age=600) == [
                        row["id"],
                        row["revision"],
                        "operator",
                    ]
                except BadSignature:
                    abort(404)
                if not internal:
                    abort(404)
            elif series_status(con, row, settings) != "eligible":
                abort(404)

            def locked_series(incorrect):
                language = event_series_locale.resolve(
                    settings["localization"], settings, {}, preview=False)[0]
                response = private(render_template(
                    "event_series_password.html", incorrect=incorrect,
                    language=language, labels=event_series_locale.labels(language)),
                    403 if incorrect else 200)
                response.headers["Content-Language"] = language
                response.headers["Referrer-Policy"] = "no-referrer"
                return response

            audience = "public" if internal else settings["visibility"]
            if audience == "team":
                if alias:
                    alias_origin = f"https://{alias}"
                    secure = secure_site(alias_origin, required=False)
                    if source_origin("https://" + request.host) != alias_origin or secure is not True:
                        abort(404)
                    if request.method == "POST":
                        if request.headers.get("Origin") != team_origin:
                            abort(403)
                        request.max_content_length = 4096
                        raw_code, digest = event_series_team_access.redeem(
                            con,
                            alias,
                            row,
                            request.form.get("team_code", ""),
                        )
                        if not current_team_digest(con, digest):
                            abort(404)
                        response = private(redirect("/", code=303))
                        response.headers["Referrer-Policy"] = "no-referrer"
                        response.set_cookie(
                            event_series_team_access.ACCESS_COOKIE,
                            raw_code,
                            max_age=event_series_team_access.ACCESS_TTL,
                            secure=True,
                            httponly=True,
                            samesite="Lax",
                            path="/",
                        )
                        response.delete_cookie(
                            event_series_team_access.BIND_COOKIE,
                            path="/",
                            secure=True,
                            httponly=True,
                            samesite="None",
                        )
                        return response
                    digest = event_series_team_access.session_digest(con, alias, row)
                    if not digest or not current_team_digest(con, digest):
                        binding = event_series_team_access.browser_binding()
                        token = event_series_team_access.challenge(
                            team_challenges,
                            alias,
                            row,
                            binding,
                        )
                        response = private(
                            render_template(
                                "event_series_team_locked.html",
                                connect_url=team_origin + url_for(
                                    "event_series_team_connect",
                                    challenge=token,
                                ),
                                language="en",
                            )
                        )
                        response.headers["Referrer-Policy"] = "no-referrer"
                        response.set_cookie(
                            event_series_team_access.BIND_COOKIE,
                            binding,
                            max_age=event_series_team_access.CHALLENGE_TTL,
                            secure=True,
                            httponly=True,
                            samesite="None",
                            path="/",
                        )
                        return response
                else:
                    secure = secure_site(team_origin, required=False)
                    if secure is None or not current_team_member(con, secure):
                        abort(404)
            elif audience == "password":
                digest = password_hash(con, row["id"])
                if not digest:
                    abort(404)
                secure = secure_site(f"https://{alias}" if alias else team_origin, required=False)
                scope = [row["id"], row["revision"]]
                if request.method == "POST":
                    request.max_content_length = 4096
                    if not library_privacy.try_password(
                        con, signing_key, "series:" + row["id"], request.form.get("password", ""), digest
                    ):
                        return locked_series(True)
                    if secure is not None:
                        ticket = (series_passwords.dumps(scope), secure)
                elif secure is None or not library_events.valid_ticket(
                    series_passwords, request.cookies.get("cueporch_series_access", ""), scope, 12 * 3600
                ):
                    return locked_series(False)

            payload = page_events(
                con,
                settings,
                preview=internal,
                audience=audience,
                link_origin=team_origin if alias else "",
            )
            language, options, viewer_settings, payload["presentation"] = event_series_locale.resolve(
                settings["localization"],
                settings,
                event_series_presentation.render(con, settings["presentation"]),
                preview=internal,
            )
            viewer_settings["upcoming_mode"] = settings["upcoming_mode"]
            language_links = [
                choice | {"href": (
                    "/?" + urlencode({"lang": choice["code"], **({"preview": token} if internal else {})})
                    if request.path == "/"
                    else url_for(
                        "event_series_view", slug=slug, lang=choice["code"], preview=token if internal else None
                    )
                )}
                for choice in options
            ]

        metadata_origin = (
            f"https://{alias}" if alias else network_runtime.public_origin(team_origin)
        )
        search_metadata = (
            public_search_metadata.metadata(
                metadata_origin,
                request.path,
                settings["title"],
                settings.get("description") or "",
            )
            if not internal and audience == "public"
            else None
        )
        resp = make_response(
            render_template(
                "event_series_view.html",
                settings=viewer_settings,
                preview=internal,
                language=language,
                labels=event_series_locale.labels(language),
                language_links=language_links,
                search_metadata=search_metadata,
                **payload,
            )
        )
        resp.headers["Content-Language"] = language
        resp.headers["Cache-Control"] = "private, no-store"
        resp.headers["Content-Security-Policy"] = "frame-ancestors 'none'"

        if internal or audience != "public":
            resp.headers["X-Robots-Tag"] = "noindex"
            resp.headers["Referrer-Policy"] = "no-referrer"

        if ticket is not None:
            resp.set_cookie(
                "cueporch_series_access",
                ticket[0],
                path=request.path,
                samesite="Lax",
                httponly=True,
                secure=ticket[1],
                max_age=43200,
            )

        return resp
