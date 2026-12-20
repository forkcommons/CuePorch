"""Branded galleries with their own publication and expiring viewer access."""

import csv
from datetime import datetime, timezone
from io import StringIO
import json
import math
import re
import safe_json
from secrets import token_urlsafe
from time import time
from urllib.parse import urlsplit
import uuid

from flask import Response, abort, make_response, render_template, request, send_file, url_for
from itsdangerous import BadSignature, URLSafeTimedSerializer
from werkzeug.security import generate_password_hash

import channel_protected
import content_rating
from catalog import video_version_key
from browser_account_security import email_key, is_loopback, json_mutation, private, same_origin, secure_site, workspace_session
from browser_account_security import token_hash, workspace_session_cookie
import folder_slack_queue
import library_analytics
import library_details
import library_list_registration
import library_mailchimp_forms
import library_peer_handoff
import library_protected_media
import library_privacy as privacy
import creator_private_mode
import library_registration
import library_video_questions
import media_bandwidth
import network_runtime
import public_search_metadata
import team_accounts
import team_group_roles
from library_appearance import brand_image, stored_image_blob
from library_interactivity import image_id, selected_ids, text_field, web_link
from library_languages import original_language, track_key, tracks_for
from library_thumbnail import selected_thumbnail, thumbnail_type
from vimeo_privacy import target_settings


SCHEMA = """
CREATE TABLE IF NOT EXISTS video_showcase(
 id TEXT PRIMARY KEY, slug TEXT UNIQUE NOT NULL, revision TEXT NOT NULL,
 settings TEXT NOT NULL, password TEXT, created TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS video_showcase_migration(
 source TEXT PRIMARY KEY, showcase TEXT NOT NULL, inventory TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS video_showcase_analytics(
 session TEXT PRIMARY KEY, showcase TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS video_showcase_analytics_by_showcase ON video_showcase_analytics(showcase);
CREATE TABLE IF NOT EXISTS audience_channel_follow(
 account TEXT NOT NULL, channel TEXT NOT NULL, PRIMARY KEY(account, channel));
CREATE INDEX IF NOT EXISTS audience_channel_follow_by_channel ON audience_channel_follow(channel);
CREATE TABLE IF NOT EXISTS video_channel_moderator(
 channel TEXT NOT NULL, member TEXT NOT NULL, PRIMARY KEY(channel, member));
CREATE INDEX IF NOT EXISTS video_channel_moderator_by_member ON video_channel_moderator(member);
CREATE TABLE IF NOT EXISTS audience_channel_invite(
 channel TEXT NOT NULL, account TEXT NOT NULL, address TEXT NOT NULL, PRIMARY KEY(channel, account));
CREATE INDEX IF NOT EXISTS audience_channel_invite_by_account ON audience_channel_invite(account);
"""
DEFAULTS = dict(
    title="Untitled showcase", description="", visibility="private", domains=[], videos=[],
    logo=None, accent="#2b7e7d", dark=False, layout="grid", size="medium", search=True,
    copy_link=True, next_video=False, loop=False, indexable=False, seo_title="", seo_description="",
    seo_keywords="", headline="", summary="", button_label="", button_url="",
    feature_image=None, channel_cover=None,
    feature_alignment="start", navigation=False, product_brand=False, grid_media="thumbnails",
    download=False, questions=False, likes=False, comments=False,
    roku_enabled=False, roku_provider="", roku_language="en-US", roku_genres="",
    channel_listed=False, channel_category="", channel_access="public",
)
VISIBILITIES = ("private", "password", "public", "embed_only")
SLUG = re.compile(r"[a-z0-9][a-z0-9-]{1,62}[a-z0-9]")


def membership_complete(record):
    if "membership_complete" in record:
        return record["membership_complete"]
    return not any(issue.startswith("Video list returned HTTP ") for issue in record.get("issues", []))


def decode_settings(raw):
    saved = safe_json.loads(raw)
    if not isinstance(saved, dict):
        saved = {}
    values = DEFAULTS | saved
    for key, default in DEFAULTS.items():
        value = saved.get(key, default)
        if default is None:
            valid = value is None or isinstance(value, str)
        elif isinstance(default, bool):
            valid = type(value) is bool
        elif isinstance(default, list):
            valid = isinstance(value, list) and all(isinstance(item, str) for item in value)
            value = list(value) if valid else []
        else:
            valid = isinstance(value, str)
        values[key] = value if valid else ([] if isinstance(default, list) else default)
    if values["visibility"] not in VISIBILITIES:
        values["visibility"] = DEFAULTS["visibility"]
    for key, allowed in (
        ("layout", ("grid", "featured")),
        ("size", ("small", "medium", "large", "extra-large")),
        ("feature_alignment", ("start", "center", "end")),
        ("grid_media", ("thumbnails", "players")),
        ("channel_access", ("public", "moderators", "invited")),
    ):
        if values[key] not in allowed:
            values[key] = DEFAULTS[key]
    return values


def import_showcases(con, records, transfer_root):
    for record in records:
        prior = con.execute("""SELECT m.inventory, s.id, s.revision, s.settings FROM video_showcase_migration m
            LEFT JOIN video_showcase s ON s.id=m.showcase WHERE m.source=?""", (record["uri"],)).fetchone()
        uid = record["id"]
        snapshot = dict(record)
        if prior:
            inventory = safe_json.loads(prior["inventory"])
            pending = inventory.get("pending_members_revision") if isinstance(inventory, dict) else None
            if pending and pending == prior["revision"]:
                if not membership_complete(record):
                    snapshot["pending_members_revision"] = pending
                else:
                    saved = safe_json.loads(prior["settings"])
                    settings = decode_settings(prior["settings"])
                    if (isinstance(saved, dict) and settings["visibility"] == "private"
                            and settings["videos"] != record["members"]):
                        settings["videos"] = record["members"]
                        con.execute("UPDATE video_showcase SET settings=?,revision=? WHERE id=?",
                                    (json.dumps(settings), uuid.uuid4().hex, prior["id"]))
            con.execute("UPDATE video_showcase_migration SET inventory=? WHERE source=?",
                        (json.dumps(snapshot), record["uri"]))
        else:
            slug = uid if not con.execute("SELECT 1 FROM video_showcase WHERE slug=?", (uid,)).fetchone() else uuid.uuid4().hex
            settings = DEFAULTS | dict(title=record["title"], description=record["description"], videos=record["members"])
            if record.get("kind") == "channel":
                candidate = urlsplit(record["source_url"]).path.rsplit("/", 1)[-1].casefold()
                if SLUG.fullmatch(candidate) and not con.execute(
                    "SELECT 1 FROM video_showcase WHERE slug=?", (candidate,)
                ).fetchone():
                    slug = candidate
                settings["channel_listed"] = True
                settings["channel_category"] = record["source_category"]
            style = record.get("source_style", {})
            settings.update({
                name: style[name]
                for name in ("accent", "dark", "layout", "next_video", "loop", "copy_link", "download",
                             "navigation", "seo_title", "seo_description", "seo_keywords")
                if name in style
            })
            for source_key, target_key in (
                ("source_logo", "logo"),
                ("source_channel_cover", "channel_cover"),
                ("source_channel_header", "feature_image"),
            ):
                asset = record.get(source_key)
                if isinstance(asset, dict) and (
                    blob := stored_image_blob(transfer_root, asset, asset.get("sha256"))
                ):
                    con.execute(
                        "INSERT OR IGNORE INTO review_logo(digest,mime,content) VALUES(?,?,?)",
                        (asset["sha256"], *blob),
                    )
                    settings[target_key] = asset["sha256"]
            revision = uuid.uuid4().hex
            if not membership_complete(record):
                snapshot["pending_members_revision"] = revision
            con.execute("INSERT INTO video_showcase VALUES(?,?,?,?,NULL,?)",
                        (uid, slug, revision, json.dumps(settings), datetime.now(timezone.utc).isoformat()))
            con.execute("INSERT INTO video_showcase_migration VALUES(?,?,?)", (record["uri"], uid, json.dumps(snapshot)))


def imported_collections(con):
    result = {}
    for source, uid, raw in con.execute("""
            SELECT m.source, s.id, s.settings FROM video_showcase_migration m JOIN video_showcase s ON s.id=m.showcase
    """):
        result[source] = (uid, decode_settings(raw)["videos"])
    return result


def get_showcase(con, value, by_slug=False):
    key = "slug" if by_slug else "id"
    row = con.execute(f"SELECT * FROM video_showcase WHERE {key}=?", (value,)).fetchone()
    if row is None:
        abort(404)
    return row


def state(row):
    return decode_settings(row["settings"])


def roku_visible(con, row, settings):
    return (settings["roku_enabled"] and settings["visibility"] == "public" and not settings["domains"]
            and not library_registration.active(con, "showcase", row["id"]))


def roku_origin(public_url):
    canonical = library_analytics.source_origin(public_url)
    if canonical.startswith("https://"):
        return canonical
    local = library_analytics.source_origin(request.host_url)
    if is_loopback(urlsplit(local).hostname) and is_loopback(request.remote_addr):
        return local
    return None


def channel_visible(settings):
    return (bool(settings.get("channel_listed")) and settings.get("visibility") == "public"
            and settings.get("channel_access", "public") == "public")


def channel_restricted(settings):
    return (bool(settings.get("channel_listed")) and settings.get("visibility") == "private"
            and settings.get("channel_access") in ("moderators", "invited"))


def search_indexable(con, row, values):
    return (values["visibility"] == "public" and values["indexable"]
            and not library_registration.active(con, "showcase", row["id"]))


def search_path(row, values):
    endpoint = "showcase_channel" if channel_visible(values) else "showcase_main"
    return url_for(endpoint, slug=row["slug"])


def summary(con, row, public_url):
    settings = state(row)
    mode = settings["visibility"]
    origin = roku_origin(public_url) if roku_visible(con, row, settings) else None
    return dict(id=row["id"], slug=row["slug"], revision=row["revision"], settings=settings,
                has_password=bool(row["password"]), created=row["created"],
                watch=url_for("showcase_main", slug=row["slug"]) if mode in ("public", "password") else None,
                embed=url_for("showcase_frame", slug=row["slug"]) if mode != "private" else None,
                roku=origin + url_for("showcase_roku", uid=row["id"]) if origin else None,
                channel=url_for("showcase_channel", slug=row["slug"])
                if channel_visible(settings) or channel_restricted(settings) else None)


def validate_settings(con, raw, lookup):
    if not isinstance(raw, dict):
        abort(422, "Enter valid showcase settings.")
    values = dict(DEFAULTS)
    for name, limit in (("title", 128), ("description", 5000), ("seo_title", 140),
                        ("seo_description", 200), ("seo_keywords", 500), ("headline", 140),
                        ("summary", 2000), ("button_label", 100), ("roku_provider", 100),
                        ("roku_genres", 250), ("channel_category", 120)):
        values[name] = text_field(raw.get(name, DEFAULTS[name]), name.replace("_", " "), limit, name == "title")
    values["button_url"] = web_link(raw.get("button_url", ""))
    if bool(values["button_label"]) != bool(values["button_url"]):
        abort(422, "Enter both a featured button label and link.")
    values["logo"] = image_id(con, raw.get("logo"))
    values["feature_image"] = image_id(con, raw.get("feature_image"))
    values["channel_cover"] = image_id(con, raw.get("channel_cover"))
    accent = raw.get("accent", DEFAULTS["accent"])
    if not isinstance(accent, str) or not re.fullmatch(r"#[A-Fa-f0-9]{6}", accent):
        abort(422, "Choose a six-digit theme color.")
    values["accent"] = accent.lower()
    for name in ("dark", "search", "copy_link", "next_video", "loop", "indexable", "roku_enabled",
                 "navigation", "product_brand", "download", "questions", "likes", "comments",
                 "channel_listed"):
        value = raw.get(name, DEFAULTS[name])
        if type(value) is not bool:
            abort(422, "Choose valid layout and playback switches.")
        values[name] = value
    for name, options in (("visibility", VISIBILITIES), ("layout", ("grid", "featured")),
                          ("size", ("small", "medium", "large", "extra-large")),
                          ("feature_alignment", ("start", "center", "end")),
                          ("grid_media", ("thumbnails", "players")),
                          ("channel_access", ("public", "moderators", "invited"))):
        value = raw.get(name, DEFAULTS[name])
        if value not in options:
            abort(422, f"Choose a valid {name}.")
        values[name] = value
    if values["channel_listed"] and values["channel_access"] != "public" and values["visibility"] != "private":
        abort(422, "Choose Private showcase visibility for a restricted channel audience.")
    domains = raw.get("domains", [])
    if not isinstance(domains, list) or len(domains) > 50:
        abort(422, "Choose up to 50 allowed embed sites.")
    try:
        values["domains"] = sorted({privacy.normalize_domain(domain) for domain in domains})
    except (ValueError, UnicodeError):
        abort(422, "Use domain names and optional ports without paths.")
    members = raw.get("videos", [])
    if not isinstance(members, list) or any(not isinstance(item, str) or item not in lookup for item in members):
        abort(422, "Choose existing library videos.")
    values["videos"] = list(dict.fromkeys(members))
    language = text_field(raw.get("roku_language", DEFAULTS["roku_language"]), "a channel language", 35, True)
    if not re.fullmatch(r"[A-Za-z]{2,3}(?:-[A-Za-z0-9]{2,8}){0,3}", language):
        abort(422, "Use a channel language tag such as en-US.")
    values["roku_language"] = language
    genres = [genre.strip().casefold().replace(" ", "-") for genre in values["roku_genres"].split(",") if genre.strip()]
    if len(genres) > 8 or any(not re.fullmatch(r"[a-z0-9][a-z0-9-]{0,39}", genre) for genre in genres):
        abort(422, "Enter up to eight comma-separated genres using letters, numbers or hyphens.")
    if values["roku_enabled"] and (not values["roku_provider"] or not genres):
        abort(422, "Enter a provider and at least one genre for Roku.")
    values["roku_genres"] = ", ".join(dict.fromkeys(genres))
    return values


def content_policy(con, work, permits, showcase, embed, ancestor, internal, *, channel_password=False):
    uid = work["id"]
    file = privacy.playback(work)
    if file is None or privacy.blocked(con, uid) or library_protected_media.managed(con, uid):
        return None
    pending = con.execute("SELECT 1 FROM library_privacy_change WHERE work=?", (uid,)).fetchone()
    handoff = library_peer_handoff.get(con, uid)
    if pending or (handoff and handoff["state"] == "pending"):
        return None
    row = privacy.get_privacy(con, uid)
    if row:
        policy = privacy.decode_settings(row["settings"])
        if policy is None:
            return None
    else:
        policy = privacy.DEFAULTS
    public_route = con.execute("SELECT 1 FROM route WHERE slug=? AND kind IN ('work','meeting')", (uid,)).fetchone()
    if not row and public_route:
        policy = (target_settings(work)[0] if work["provider"] == "vimeo"
                  else dict(privacy.DEFAULTS, visibility="public", embed="anywhere"))
    if internal:
        return file, policy
    if creator_private_mode.restricted(con, uid):
        return None
    if not permits(work, policy):
        return None
    if (channel_password and not embed and row and row["password_hash"]
            and policy["visibility"] == "password"
            and not privacy.protected_route(con, uid)):
        return file, policy
    mode = policy["visibility"]
    if showcase["visibility"] == "public" and mode != "public":
        return None
    if not embed and (showcase["visibility"] == "public" or mode == "public"):
        return (file, policy) if mode == "public" else None
    if mode == "private":
        return None
    if showcase["visibility"] != "password" and mode not in ("public", "embed_only"):
        return None
    if policy["embed"] == "disabled":
        return None
    if policy["embed"] == "domains" and not privacy.allowed_ancestor(ancestor, policy["domains"]):
        return None
    return file, policy


def register(app, tx, staff, credential_owner, read_works, title_for, root, operator, permits, public_url, questions_enabled,
             viewing_preferences, team_origin, operator_name, team_member, can_edit, action):
    access = URLSafeTimedSerializer(operator, salt="cueporch-showcase-access")
    media = URLSafeTimedSerializer(operator, salt="cueporch-showcase-media")
    member_access = URLSafeTimedSerializer(operator, salt="cueporch-showcase-member-access")
    registration = URLSafeTimedSerializer(operator, salt="cueporch-showcase-registration")
    telemetry = URLSafeTimedSerializer(operator, salt="cueporch-showcase-analytics")
    watch_sharing = URLSafeTimedSerializer(operator, salt="cueporch-showcase-watch-sharing")
    trusted_proxies = library_analytics.configured_proxies()

    def library():
        return {work["id"]: work for work in read_works() if work.get("asset_type", "video") == "video"}

    def channel_principals(con, row, values):
        secure = secure_site(team_origin, required=False)
        if secure is None:
            return []
        out = []
        channel = row["id"]
        member = team_accounts.current(con, secure)
        if member is not None:
            role = member["role"]
            allowed = role in team_accounts.MANAGERS
            if not allowed and role in team_accounts.CONTRIBUTORS:
                allowed = con.execute(
                    "SELECT 1 FROM video_channel_moderator WHERE channel=? AND member=?",
                    (channel, member["id"]),
                ).fetchone() is not None
            if allowed:
                out.append(["team", member["id"]])
        if values["channel_access"] == "invited":
            digest = workspace_session("viewer", secure)
            if digest:
                viewer = con.execute(
                    "SELECT a.id FROM audience_session s"
                    " JOIN audience_account a ON a.id=s.account"
                    " JOIN audience_channel_invite i ON i.account=a.id AND i.channel=? AND i.address=a.email"
                    " JOIN account_verified_email e ON e.scope='viewer' AND e.account=a.id AND e.address=a.email"
                    " WHERE s.token_hash=? AND s.expires>?",
                    (channel, digest, time()),
                ).fetchone()
                if viewer is not None:
                    out.append(["viewer", viewer["id"]])
        return out

    @app.get("/team/channels")
    def team_channels_page():
        return private(render_template("team_channels.html"))

    @app.get("/api/team/channels")
    def team_channels():
        same_origin(secure_site(team_origin))
        with tx() as con:
            manager = bool(operator_name(con))
            if manager:
                rows = con.execute("SELECT * FROM video_showcase ORDER BY created DESC")
            else:
                member = team_member(con)
                if not member:
                    abort(401, "Sign in to your team account.")
                rows = con.execute("""SELECT s.* FROM video_showcase s
                    JOIN video_channel_moderator m ON m.channel=s.id
                    WHERE m.member=? ORDER BY s.created DESC""", (member["id"],)) if (
                        member["role"] in team_accounts.CONTRIBUTORS) else ()
            channels = []
            for row in rows:
                values = state(row)
                if values["channel_listed"] and (manager or channel_visible(values) or channel_restricted(values)):
                    channels.append(dict(id=row["id"], title=values["title"], slug=row["slug"]))
            return private(dict(channels=channels, manage=manager))

    @app.route("/api/team/channels/<uid>/moderators", methods=["GET", "PUT"])
    def channel_moderators(uid):
        secure = secure_site(team_origin)
        same_origin(secure)
        with tx() as con:
            if not operator_name(con):
                abort(403)
            row = get_showcase(con, uid)
            if not state(row)["channel_listed"]:
                abort(404)
            eligible = con.execute(f"""SELECT m.id, m.name FROM team_member m
                WHERE m.removed IS NULL AND ({team_group_roles.EFFECTIVE_ROLE}) IN (?,?)
                ORDER BY m.name COLLATE NOCASE, m.id""", team_accounts.CONTRIBUTORS).fetchall()
            assigned = {item[0] for item in con.execute(
                "SELECT member FROM video_channel_moderator WHERE channel=?", (uid,))}
            revision = row["revision"]
            if request.method == "PUT":
                request.max_content_length = 128 * 1024
                body = json_mutation(secure, team_accounts.MUTATION_HEADER)
                if body.get("revision") != revision:
                    abort(409, "This channel changed. Reload it before saving.")
                ids = body.get("members")
                if not isinstance(ids, list) or any(not isinstance(item, str) for item in ids):
                    abort(422, "Select active contributors.")
                selected = set(ids)
                if len(selected) != len(ids) or selected - {item["id"] for item in eligible}:
                    abort(422, "Select active contributors.")
                if selected != assigned:
                    con.execute("DELETE FROM video_channel_moderator WHERE channel=?", (uid,))
                    con.executemany("INSERT INTO video_channel_moderator VALUES(?,?)",
                                    ((uid, item) for item in ids))
                    revision = uuid.uuid4().hex
                    con.execute("UPDATE video_showcase SET revision=? WHERE id=?", (revision, uid))
                    assigned = selected
            return private(dict(revision=revision, members=[dict(
                id=item["id"], name=item["name"], assigned=item["id"] in assigned,
            ) for item in eligible]))

    @app.route("/api/team/channels/<uid>/viewers", methods=["GET", "PUT"])
    def team_channel_viewers(uid):
        secure = secure_site(team_origin)
        same_origin(secure)
        with tx() as con:
            if not operator_name(con):
                abort(403)
            row = get_showcase(con, uid)
            values = state(row)
            if not channel_restricted(values) or values["channel_access"] != "invited":
                abort(404)
            revision = row["revision"]
            current = {(item["account"], item["address"]) for item in con.execute(
                "SELECT account, address FROM audience_channel_invite WHERE channel=?", (uid,))}
            emails = sorted(address for _, address in current)
            if request.method == "PUT":
                request.max_content_length = 128 * 1024
                body = json_mutation(secure, team_accounts.MUTATION_HEADER)
                if body.get("revision") != revision:
                    abort(409, "This channel changed. Reload it before saving.")
                raw = body.get("emails")
                if not isinstance(raw, list) or any(not isinstance(item, str) for item in raw):
                    abort(422, "Enter valid email addresses.")
                normalized = []
                seen = set()
                for item in raw:
                    key = email_key(item)
                    if key in seen:
                        abort(422, "Duplicate email addresses.")
                    seen.add(key)
                    normalized.append(key)
                accounts = []
                for key in normalized:
                    acct = con.execute("""
                        SELECT a.id FROM audience_account a
                        JOIN account_verified_email v
                          ON v.scope='viewer' AND v.account=a.id AND v.address=a.email
                        WHERE a.email=? COLLATE NOCASE
                    """, (key,)).fetchone()
                    if not acct:
                        abort(422, "Every address must belong to a verified account.")
                    accounts.append((acct[0], key))
                emails = sorted(key for _, key in accounts)
                if set(accounts) != current:
                    con.execute("DELETE FROM audience_channel_invite WHERE channel=?", (uid,))
                    con.executemany(
                        "INSERT INTO audience_channel_invite(channel,account,address) VALUES(?,?,?)",
                        ((uid, account, address) for account, address in accounts))
                    revision = uuid.uuid4().hex
                    con.execute("UPDATE video_showcase SET revision=? WHERE id=?", (revision, uid))
            return private(dict(revision=revision, emails=emails))

    @app.route("/api/team/channels/<uid>", methods=["GET", "PUT"])
    def team_channel(uid):
        secure = secure_site(team_origin)
        same_origin(secure)
        with tx() as con:
            manager = bool(operator_name(con))
            member = None if manager else team_member(con)
            if not manager and (not member or member["role"] not in team_accounts.CONTRIBUTORS
                    or not con.execute("SELECT 1 FROM video_channel_moderator WHERE channel=? AND member=?",
                                       (uid, member["id"])).fetchone()):
                abort(404)
            row = get_showcase(con, uid)
            values = state(row)
            if not (channel_visible(values) or channel_restricted(values)):
                abort(404)
            video_policy = values | {"visibility": "public"} if channel_restricted(values) else values
            available = {key: work for key, work in library().items()
                         if content_policy(con, work, permits, video_policy, False, "", False)}
            choices = {key: work for key, work in available.items() if manager or can_edit(con, member, key)}
            revision = row["revision"]
            current = values["videos"]
            if request.method == "PUT":
                request.max_content_length = 512 * 1024
                body = json_mutation(secure, team_accounts.MUTATION_HEADER)
                if body.get("revision") != revision:
                    abort(409, "This channel changed. Reload it before saving.")
                videos = body.get("videos")
                visible = {key for key in current if key in available}
                if (not isinstance(videos, list)
                        or any(not isinstance(key, str) or key not in visible and key not in choices for key in videos)
                        or len(videos) != len(set(videos))):
                    abort(422, "Choose videos available to publish in this channel.")
                # Replace visible positions while retaining members the curator cannot see.
                ordered = iter(videos)
                updated = []
                for key in current:
                    replacement = next(ordered, None) if key in visible else key
                    if replacement is not None:
                        updated.append(replacement)
                updated.extend(ordered)
                if updated != current:
                    revision = uuid.uuid4().hex
                    values["videos"] = updated
                    con.execute("UPDATE video_showcase SET revision=?,settings=? WHERE id=?",
                                (revision, json.dumps(values), uid))
                    for key in videos:
                        if key not in visible:
                            folder_slack_queue.enqueue(con, key, "showcase")
            return private(dict(id=uid, title=values["title"], slug=row["slug"], revision=revision,
                                videos=[dict(id=key, title=title_for(con, available[key]))
                                        for key in values["videos"] if key in available],
                                choices=[dict(id=key, title=title_for(con, work)) for key, work in choices.items()]))

    @app.get("/operator/showcases")
    def operator_showcases():
        return render_template("showcase_editor.html", public_url=public_url)

    @app.route("/api/showcases", methods=["GET", "POST"])
    def all_showcases():
        staff()
        with tx() as con:
            if request.method == "GET":
                return [summary(con, row, public_url)
                        for row in con.execute("SELECT * FROM video_showcase ORDER BY created DESC")]
            uid = uuid.uuid4().hex
            con.execute("INSERT INTO video_showcase VALUES(?,?,?,?,NULL,?)",
                        (uid, uid, uuid.uuid4().hex, json.dumps(DEFAULTS), datetime.now(timezone.utc).isoformat()))
            return summary(con, get_showcase(con, uid), public_url), 201

    @app.post("/api/showcases/selected-videos")
    def add_selected_videos():
        staff()
        request.max_content_length = 128 * 1024
        body = request.get_json()
        if not isinstance(body, dict):
            abort(422, "Select videos and showcases.")
        works = selected_ids(body.get("works"), "videos")
        destinations = selected_ids(body.get("showcases"), "showcases")
        added = 0
        with tx() as con:
            available = library()
            if any(work not in available or privacy.blocked(con, work) for work in works):
                abort(422, "Choose existing videos that are available for showcases.")
            rows = [get_showcase(con, uid) for uid in destinations]
            for row in rows:
                values = state(row)
                members = set(values["videos"])
                new = [work for work in works if work not in members]
                if new:
                    values["videos"].extend(new)
                    con.execute("UPDATE video_showcase SET revision=?,settings=? WHERE id=?",
                                (uuid.uuid4().hex, json.dumps(values), row["id"]))
                    for work in new:
                        folder_slack_queue.enqueue(con, work, "showcase")
                    added += len(new)
        return dict(showcases=len(rows), added=added)

    @app.route("/api/showcases/<uid>", methods=["GET", "PUT", "DELETE", "POST"])
    def operator_showcase(uid):
        staff()
        with tx() as con:
            row = get_showcase(con, uid)
            if request.method == "GET":
                return summary(con, row, public_url)
            if request.method == "DELETE":
                con.execute("DELETE FROM audience_channel_follow WHERE channel=?", (uid,))
                con.execute("DELETE FROM audience_channel_invite WHERE channel=?", (uid,))
                con.execute("DELETE FROM video_channel_moderator WHERE channel=?", (uid,))
                channel_protected.clear(con, uid)
                con.execute("DELETE FROM video_showcase WHERE id=?", (uid,))
                con.execute("DELETE FROM viewer_form WHERE kind='showcase' AND subject=?", (uid,))
                library_registration.clear_showcase_watch_permissions(con, uid)
                con.execute("DELETE FROM viewer_registrant WHERE kind='showcase' AND subject=?", (uid,))
                library_mailchimp_forms.stop(con,"showcase",uid)
                library_list_registration.stop_all(con,"showcase",uid)
                return "", 204
            if request.method == "POST":
                new_id = uuid.uuid4().hex
                values = state(row)
                values.update(title=(values["title"][:118] + " (copy)"), visibility="private", indexable=False,
                              roku_enabled=False, channel_listed=False, channel_access="public")
                con.execute("INSERT INTO video_showcase VALUES(?,?,?,?,NULL,?)",
                            (new_id, new_id, uuid.uuid4().hex, json.dumps(values), datetime.now(timezone.utc).isoformat()))
                return summary(con, get_showcase(con, new_id), public_url), 201
            request.max_content_length = 512 * 1024
            body = request.get_json()
            if not isinstance(body, dict) or body.get("revision") != row["revision"]:
                abort(409, "This showcase changed. Reopen it before saving.")
            slug = body.get("slug")
            if not isinstance(slug, str) or not SLUG.fullmatch(slug):
                abort(422, "Use a showcase link name with letters, numbers and hyphens.")
            if con.execute("SELECT 1 FROM video_showcase WHERE slug=? AND id<>?", (slug, uid)).fetchone():
                abort(409, "This showcase link name is already used.")
            values = validate_settings(con, body.get("settings"), library())
            password = body.get("password", "")
            if not isinstance(password, str) or len(password) > 256:
                abort(422, "Enter a password of up to 256 characters.")
            if not password.strip():
                password = ""
            hashed = (generate_password_hash(password) if password else row["password"]) if values["visibility"] == "password" else None
            if values["visibility"] == "password" and not hashed:
                abort(422, "Set a password for this showcase.")
            old_values = state(row)
            if values != old_values or slug != row["slug"] or hashed != row["password"]:
                scope = ("channel_listed", "channel_access", "visibility")
                if any(values[key] != old_values[key] for key in scope):
                    channel_protected.clear(con, uid)
                con.execute("UPDATE video_showcase SET slug=?,revision=?,settings=?,password=? WHERE id=?",
                            (slug, uuid.uuid4().hex, json.dumps(values), hashed, uid))
                if not channel_visible(values):
                    con.execute("DELETE FROM audience_channel_follow WHERE channel=?", (uid,))
                if not channel_restricted(values) or values["channel_access"] != "invited":
                    con.execute("DELETE FROM audience_channel_invite WHERE channel=?", (uid,))
                previous = set(state(row)["videos"])
                for work in values["videos"]:
                    if work not in previous:
                        folder_slack_queue.enqueue(con, work, "showcase")
            return summary(con, get_showcase(con, uid), public_url)

    @app.route("/api/showcases/<uid>/channel-playback", methods=["GET", "POST"])
    def showcase_channel_playback(uid):
        with tx() as con:
            name = operator_name(con)
            if not name:
                abort(403)
            if name.startswith('team:'):
                member = team_member(con)
                if not member or member['role'] != 'owner':
                    abort(403)
                secure = secure_site(team_origin)
                same_origin(secure)
            row = get_showcase(con, uid)
            values = state(row)
            if not (channel_visible(values) or channel_restricted(values)):
                abort(403)
            scope = values['channel_access']
            if request.method == 'POST':
                body = json_mutation(secure, team_accounts.MUTATION_HEADER) if name.startswith('team:') else request.get_json()
                if not isinstance(body, dict):
                    abort(400)
                if body.get('revision') != row['revision'] or body.get('scope') != scope:
                    abort(409)
                work_id = body.get('work')
                allowed = body.get('allowed')
                grant_revision = body.get('grant_revision')
                if not isinstance(work_id, str) or not isinstance(allowed, bool) or not (grant_revision is None or isinstance(grant_revision, str)):
                    abort(400)
                work = library().get(work_id)
                policy = privacy.get_privacy(con, work_id) if work else None
                if allowed:
                    if not work or not policy or work_id not in values['videos'] or not content_policy(con, work, permits, values, False, '', False, channel_password=True):
                        abort(403)
                channel_protected.save(con, uid, work_id, policy['revision'] if policy else None, scope, grant_revision, allowed, action)
            return private(dict(revision=row['revision'], scope=scope, grants=[dict(item) for item in channel_protected.list_grants(con, uid)]))

    @app.post("/api/showcases/<uid>/preview")
    def issue_showcase_preview(uid):
        staff()
        with tx() as con:
            row = get_showcase(con, uid)
            ticket = access.dumps([uid, row["revision"], "operator"])
            return dict(preview=url_for("showcase_main", slug=row["slug"], preview=ticket))

    @app.route("/api/showcases/<uid>/registration", methods=["GET", "PUT", "POST"])
    def showcase_registration(uid):
        staff()
        with tx() as con:
            get_showcase(con, uid)
            source = con.execute("SELECT source FROM video_showcase_migration WHERE showcase=?", (uid,)).fetchone()
            return private(library_registration.operator_form(con, "showcase", uid,
                                                              vimeo_source=source["source"] if source else None,
                                                              credential_owner=credential_owner))

    @app.post("/api/showcases/<uid>/registration/import")
    def import_showcase_registrants(uid):
        staff()
        with tx() as con:
            get_showcase(con, uid)
            response = make_response(library_registration.import_registrants(con, "showcase", uid))
            response.headers["Cache-Control"] = "private, no-store"
            return response

    @app.get("/api/showcases/<uid>/registration/export")
    def export_showcase_registration(uid):
        staff()
        with tx() as con:
            get_showcase(con, uid)
            return library_registration.export(con, "showcase", uid)

    @app.get("/api/showcases/<uid>/analytics")
    def showcase_analytics_report(uid):
        staff()
        first, last, start, end = library_analytics.bounds()
        with tx() as con:
            get_showcase(con, uid)
            counts = library_analytics.COUNTS
            scope = """FROM video_showcase_analytics g JOIN video_analytics_session s ON s.id=g.session
                       WHERE g.showcase=? AND s.created>=? AND s.created<?"""
            args = (uid, start, end)
            totals = library_analytics.metrics(con.execute(f"SELECT {counts} {scope}", args).fetchone())
            rows = con.execute(f"""SELECT date(s.created, 'unixepoch') AS day,{counts} {scope}
                                   GROUP BY day ORDER BY day""", args)
            daily = [dict(day=row["day"], **library_analytics.metrics(row)) for row in rows]
        if request.args.get("format") == "csv":
            output = StringIO()
            fields = ["day", "impressions", "views", "finishes", "watched_seconds"]
            writer = csv.DictWriter(output, fields, extrasaction="ignore")
            writer.writeheader()
            writer.writerows(daily)
            return Response(output.getvalue(), mimetype="text/csv", headers={
                "Content-Disposition": "attachment; filename=cueporch-showcase-analytics.csv",
                "Cache-Control": "private, no-store"})
        response = make_response(dict(date_from=first.isoformat(), date_to=last.isoformat(), totals=totals, daily=daily))
        response.cache_control.private = True
        response.cache_control.no_store = True
        return response

    def unlock(row):
        with tx() as con:
            return privacy.try_password(con, operator, row["id"], request.form.get("password", ""), row["password"])

    def entry(con, work, token, sharing, values, internal, embed, context=None, member_registration=None, watch=None):
        uid = work["id"]
        details = library_details.details_for(con, work)
        sample = telemetry.dumps([token, uuid.uuid4().hex, context, watch]) if context else None
        questions = (question_session(con, work, token, "embed" if embed else "watch")
                     if not internal and values["questions"] else None)
        community = not embed and not internal and sharing["visibility"] == "public"
        return dict(id=uid, title=title_for(con, work),
                    description=details.get("description", ""),
                    media=url_for("showcase_file", token=token),
                    download=url_for("showcase_file", token=token, download=1)
                    if not internal and values["download"] and sharing.get("download") else None,
                    analytics=url_for("showcase_analytics_sample", sample=sample) if sample else None,
                    questions=questions,
                    registration=member_registration,
                    likes=community and values["likes"],
                    comments=community and values["comments"],
                    poster=url_for("showcase_file", token=token, poster=1)
                    if selected_thumbnail(con, work) else None,
                    captions=[dict(language=track.get("language") or "und", key=track_key(track),
                                   url=url_for("showcase_file", token=token, track=index))
                              for index, track in enumerate(tracks_for(work))])

    def viewer(slug, embed, *, channel=False):
        with tx() as con:
            row = get_showcase(con, slug, by_slug=True)
        values = state(row)
        restricted = channel and channel_restricted(values)
        if channel and not (channel_visible(values) or restricted):
            abort(404)
        mode = values["visibility"]
        internal = False
        ancestor = request.referrer or ""
        ancestors = "'none'" if not embed else "*"
        if preview := request.args.get("preview"):
            try:
                internal = access.loads(preview, max_age=600) == [row["id"], row["revision"], "operator"]
            except BadSignature:
                abort(404)
            if not internal:
                abort(404)
            ancestors = "'self'"
        principal = None
        if not internal:
            if restricted:
                with tx() as con:
                    principal = next(iter(channel_principals(con, row, values)), None)
                if not principal:
                    return private(render_template("channel_sign_in.html", next_path=request.path), 403)
            if (mode == "private" and not restricted) or (mode == "embed_only" and not embed):
                abort(404)
            if embed:
                if request.method == "POST":
                    try:
                        owner, revision, ancestor = access.loads(request.form.get("frame", ""), max_age=1200)
                    except (BadSignature, ValueError):
                        abort(403)
                    if (owner, revision) != (row["id"], row["revision"]):
                        abort(403)
                if not ancestor or (values["domains"] and not privacy.allowed_ancestor(ancestor, values["domains"])):
                    abort(403, "This showcase is available only on an allowed website.")
                if values["domains"]:
                    ancestors = privacy.frame_policy(values["domains"])
        if not embed:
            ancestor = request.host_url
        origin = library_analytics.source_origin(ancestor)
        if embed and origin == "Unknown":
            abort(403)
        enrollment = request.form.get("enrollment", "")
        locked = not internal and not enrollment and mode == "password" and (request.method != "POST" or not unlock(row))
        entries = []
        frame = access.dumps([row["id"], row["revision"], origin]) if embed else None
        logo = None
        feature_image = None
        form = None
        form_token = None
        form_error = None
        registration_view = None
        indexable = False
        search_metadata = None
        watch = watch_cookie = None
        offer_watch = False
        watch_secure = secure_site(public_url or team_origin, required=False)
        if not locked:
            with tx() as con:
                current = get_showcase(con, row["id"])
                if current["revision"] != row["revision"]:
                    abort(409, "Reopen the showcase. Its settings have changed.")
                if principal and principal not in channel_principals(con, current, values):
                    abort(404)
                form = None if internal else library_registration.active(con, "showcase", row["id"])
                indexable = not internal and not embed and search_indexable(con, row, values)
                if indexable:
                    cover = values["channel_cover"] if channel_visible(values) else None
                    search_metadata = public_search_metadata.metadata(
                        network_runtime.public_origin(public_url), search_path(row, values),
                        values["seo_title"] or values["title"],
                        values["seo_description"] or values["description"],
                        image=url_for("showcase_channel_cover", slug=slug, digest=cover) if cover else None,
                    )
                form_revision = form["revision"] if form else None
                offer_watch = (not embed and watch_secure is not None and form and form["attendance_analytics"]
                               and library_analytics.permitted())
                scope = [row["id"], row["revision"], form_revision, origin, embed]
                if principal:
                    scope.append(principal)
                admitted = False
                sign_on = None
                if enrollment:
                    try:
                        issued = registration.loads(enrollment, max_age=1200)
                    except BadSignature:
                        abort(403, "Open the registration form again.")
                    if not form or scope != issued:
                        abort(403, "Open the registration form again.")
                    def on_verified(email_key):
                        nonlocal watch, watch_cookie
                        permission = library_registration.showcase_watch_permission(
                            con, row["id"], email_key, request.form.get("share_watch_time") == "yes")
                        if permission:
                            browser = workspace_session("showcase-watch", watch_secure)
                            if not browser:
                                watch_cookie = token_urlsafe(32)
                                browser = token_hash(watch_cookie)
                            watch = [permission, browser]

                    admitted, sign_on, form_error = library_registration.admit(
                        con, "showcase", row["id"], form, scope, on_verified=on_verified if offer_watch else None)
                if form and not admitted:
                    form_token = registration.dumps(scope)
                    registration_view = library_registration.presentation(con, form, sign_on, mailchimp_target=("showcase", row["id"], scope))
                logo = brand_image(con, values["logo"])
                if not form_token:
                    feature_image = brand_image(con, values["feature_image"])
                    context = (library_analytics.request_context(trusted_proxies)
                               if not internal and library_analytics.permitted() else None)
                    works = library()
                    preference = viewing_preferences(con) if channel and not internal else None
                    video_policy = values | {"visibility": "public"} if restricted else values
                    for uid in values["videos"]:
                        work = works.get(uid)
                        if not work:
                            continue
                        if not privacy.can_view_region(con, uid, trusted_proxies):
                            continue
                        if preference is not None and content_rating.filtered(preference, library_details.details_for(con, work)):
                            continue
                        member_form = None if internal else library_registration.active(con, "video", uid)
                        member_revision = member_form["revision"] if member_form else None
                        policy = privacy.get_privacy(con, uid)
                        channel_grant = None
                        if channel and not internal and not embed and policy and policy["password_hash"]:
                            channel_grant = channel_protected.current(con, row["id"], uid, policy["revision"], values["channel_access"])
                        allowed = content_policy(con, work, permits, video_policy, embed, origin, internal,
                                                 channel_password=bool(channel_grant))
                        if not allowed:
                            continue
                        _, sharing = allowed
                        claims = [row["id"], row["revision"], uid, video_version_key(work),
                                  policy["revision"] if policy else None, internal, embed, origin, form_revision, member_revision]
                        if principal:
                            claims.append(principal)
                        if channel_grant is not None or watch:
                            claims.append({"channel_password": channel_grant, "watch": watch})
                        if member_form and member_form["timing"] == "before":
                            token = member_access.dumps(claims)
                            entries.append(dict(id=uid, title=title_for(con, work),
                                                description=library_details.details_for(con, work).get("description", ""),
                                                registration=dict(timing="before", time_seconds=0,
                                                                  url=url_for("showcase_member_registration", token=token, before=1)),
                                                media=None, download=None, analytics=None, questions=None,
                                                likes=False, comments=False, poster=None, captions=[]))
                            continue
                        token = media.dumps(claims)
                        member_registration = (
                            dict(timing=member_form["timing"], time_seconds=member_form["time_seconds"],
                                 url=url_for("showcase_member_registration", token=token))
                            if member_form else None
                        )
                        entries.append(entry(con, work, token, sharing, values, internal, embed,
                                             context=context, member_registration=member_registration, watch=watch))
        selection = request.args.get("video")
        playing = next((index for index, entry in enumerate(entries) if entry["id"] == selection), 0)
        response = make_response(render_template("showcase_view.html", settings=values, entries=entries, logo=logo,
                                                indexable=indexable, search_metadata=search_metadata,
                                                playing=playing,
                                                feature_image=feature_image,
                                                locked=locked, wrong=locked and request.method == "POST",
                                                unlock_token=frame, embed=embed, internal=internal,
                                                channel_slug=row["slug"] if channel and not internal and not restricted else None,
                                                registration=registration_view, enrollment=form_token,
                                                registration_error=form_error,
                                                offer_attendee_sharing=offer_watch and sign_on and sign_on["step"] == "code",
                                                watch_sharing=watch_sharing.dumps(watch) if watch else None),
                                 401 if locked and request.method == "POST" else 422 if form_error else 200)
        if watch_cookie:
            workspace_session_cookie(response, "showcase-watch", watch_secure, 3600, watch_cookie)
        response.cache_control.no_store = True
        response.cache_control.private = True
        response.headers["Content-Security-Policy"] = f"frame-ancestors {ancestors}"
        response.headers["Referrer-Policy"] = "no-referrer"
        if not indexable:
            response.headers["X-Robots-Tag"] = "noindex, nofollow"
        return response

    @app.route("/showcases/<slug>", methods=["GET", "POST"])
    def showcase_main(slug):
        return viewer(slug, False)

    @app.route("/channels/<slug>", methods=["GET", "POST"])
    def showcase_channel(slug):
        return viewer(slug, False, channel=True)

    @app.get("/channels/<slug>/cover/<digest>")
    def showcase_channel_cover(slug, digest):
        with tx() as con:
            settings = state(get_showcase(con, slug, by_slug=True))
            if not channel_visible(settings) or settings["channel_cover"] != digest:
                abort(404)
            row = con.execute(
                "SELECT mime, content FROM review_logo WHERE digest = ?",
                (digest,),
            ).fetchone()
            if row is None:
                abort(404)
        response = make_response(row["content"])
        response.mimetype = row["mime"]
        response.cache_control.private = True
        response.cache_control.no_store = True
        response.headers["X-Content-Type-Options"] = "nosniff"
        return response

    @app.route("/showcases/<slug>/embed", methods=["GET", "POST"])
    def showcase_frame(slug):
        return viewer(slug, True)

    def resolve_grant(con, token, signer, max_age):
        try:
            claims = signer.loads(token, max_age=max_age)
            uid, version, work_id, cut, privacy_revision, internal, embed, origin, form_revision, *member_tail = claims
            channel_grant = None
            if member_tail and isinstance(member_tail[-1], dict):
                channel_grant = member_tail.pop().get("channel_password")
            if len(member_tail) > 2:
                raise ValueError
            member_revision = member_tail[0] if member_tail else None
            principal = member_tail[1] if len(member_tail) == 2 else None
            if len(member_tail) == 2 and (
                not isinstance(principal, list) or len(principal) != 2 or principal[0] not in ("team", "viewer")
            ):
                raise ValueError
            if internal:
                signer.loads(token, max_age=600)
        except (BadSignature, ValueError):
            abort(404)
        row = get_showcase(con, uid)
        values = state(row)
        work = library().get(work_id)
        policy = privacy.get_privacy(con, work_id)
        if (row["revision"] != version or work_id not in values["videos"] or not work
                or video_version_key(work) != cut or (policy["revision"] if policy else None) != privacy_revision):
            abort(404)
        if channel_grant is not None:
            if (internal or embed or not (channel_visible(values) or channel_restricted(values))
                    or channel_protected.current(con, row["id"], work_id, privacy_revision, values["channel_access"]) != channel_grant):
                abort(404)
        if principal is not None:
            if (internal or embed or not channel_restricted(values)
                    or principal not in channel_principals(con, row, values)):
                abort(404)
        elif not internal and channel_restricted(values):
            abort(404)
        member_form = None if internal else library_registration.active(con, "video", work_id)
        current_member_revision = member_form["revision"] if member_form else None
        if member_revision != current_member_revision:
            abort(404)
        form = None if internal else library_registration.active(con, "showcase", uid)
        if (form["revision"] if form else None) != form_revision:
            abort(404)
        video_policy = values | {"visibility": "public"} if principal is not None else values
        allowed = content_policy(con, work, permits, video_policy, embed, origin, internal,
                                 channel_password=bool(channel_grant))
        if not allowed:
            abort(404)
        return uid, work, values, allowed, internal, embed, claims, member_form


    def authorized_media(con, token):
        grant = resolve_grant(con, token, media, 3600)[:6]
        work = grant[1]
        if not work or not privacy.can_view_region(con, work["id"], trusted_proxies):
            abort(404)
        return grant

    @app.route("/showcase-registration/<token>", methods=["GET", "POST"])
    def showcase_member_registration(token):
        if request.headers.get("Sec-Fetch-Dest") not in ("iframe", "frame"):
            abort(404)
        with tx() as con:
            before = request.args.get("before") == "1"
            signer = member_access if before else media
            max_age = 1200 if before else 3600
            _, work, values, allowed, internal, embed, claims, form = resolve_grant(
                con, token, signer, max_age
            )
            if not work or not privacy.can_view_region(con, work["id"], trusted_proxies):
                abort(404)
            if internal or not form or ((form["timing"] == "before") != before):
                abort(404)
            scope = ["showcase-member", token, form["revision"]]
            admitted = False
            sign_on = None
            error = None
            release = None
            if request.method == "POST":
                try:
                    enrollment_payload = registration.loads(
                        request.form.get("enrollment", ""), max_age=1200
                    )
                except BadSignature:
                    abort(403)
                if enrollment_payload != scope:
                    abort(403)
                admitted, sign_on, error = library_registration.admit(
                    con, "video", work["id"], form, scope
                )
                if admitted and before:
                    context = library_analytics.request_context(trusted_proxies) if library_analytics.permitted() else None
                    watch = claims[-1].get("watch") if isinstance(claims[-1], dict) else None
                    release = entry(con, work, media.dumps(claims), allowed[1], values, internal, embed,
                                    context=context, watch=watch)
            registration_view = None
            if not admitted:
                registration_view = library_registration.presentation(
                    con,
                    form,
                    sign_on,
                    mailchimp_target=("video", work["id"], scope),
                )
            html = render_template(
                "showcase_member_registration.html",
                complete=admitted,
                registration=registration_view,
                enrollment=registration.dumps(scope),
                registration_error=error,
                release=release,
            )
            response = make_response(html, 422 if error else 200)
            response.headers["Cache-Control"] = "private, no-store"
            if not embed:
                frame_ancestors = "'self'"
            elif values.get("domains"):
                frame_ancestors = "'self' " + privacy.frame_policy(values["domains"])
            else:
                frame_ancestors = "*"
            response.headers["Content-Security-Policy"] = (
                "frame-ancestors " + frame_ancestors
            )
            response.headers["Referrer-Policy"] = "no-referrer"
            return response

    def question_work(con, token):
        _, work, values, _, internal, _ = authorized_media(con, token)
        if internal or not values["questions"]:
            abort(404)
        return work

    question_session = library_video_questions.register(
        app, tx, root, operator.encode("utf-8"), library_analytics.source_origin(public_url), questions_enabled,
        question_work, resource="showcase-questions",
    )

    @app.post("/showcase-observation/<sample>")
    def showcase_analytics_sample(sample):
        try:
            token, session, context, *sharing = telemetry.loads(sample, max_age=3600)
        except (BadSignature, ValueError):
            abort(404)
        request.max_content_length = 128 * 1024
        with tx() as con:
            uid, work, _, _, internal, _ = authorized_media(con, token)
            if internal:
                abort(404)
            if library_analytics.permitted():
                permission = None
                if sharing and sharing[0]:
                    permission, browser = sharing[0]
                    secure = secure_site(public_url or team_origin, required=False)
                    if secure is None or workspace_session("showcase-watch", secure) != browser:
                        abort(404)
                library_analytics.record(con, work, session, "showcase", request.get_json(), context,
                                         source_language=original_language(work))
                con.execute("INSERT OR IGNORE INTO video_showcase_analytics VALUES(?,?)", (session, uid))
                if permission:
                    library_registration.add_showcase_watch_sample(con, uid, permission, session)
        return "", 204

    @app.delete("/showcase-watch-sharing/<token>")
    def stop_showcase_watch_sharing(token):
        secure = secure_site(public_url or team_origin)
        same_origin(secure)
        try:
            permission, browser = watch_sharing.loads(token, max_age=3600)
        except (BadSignature, ValueError):
            abort(404)
        if workspace_session("showcase-watch", secure) != browser:
            abort(404)
        with tx() as con:
            library_registration.revoke_showcase_watch_permission(con, permission)
        return "", 204

    @app.get("/showcase-media/<token>")
    def showcase_file(token):
        with tx() as con:
            _, work, values, allowed, internal, _ = authorized_media(con, token)
            copy, sharing = allowed
            download = request.args.get("download") == "1"
            if download and (internal or not values["download"] or not sharing.get("download")
                             or "poster" in request.args or "track" in request.args):
                abort(403)
            digest, kind = copy["sha256"], "video/mp4"
            if request.args.get("poster") == "1":
                digest, kind = selected_thumbnail(con, work), None
            if "track" in request.args:
                index = request.args.get("track", -1, type=int)
                tracks = tracks_for(work)
                if not 0 <= index < len(tracks):
                    abort(404)
                digest, kind = tracks[index]["sha256"], "text/vtt"
        return serve_file(work["id"], digest, kind, download)

    def serve_file(work_id, digest, kind, download=False):
        path = root / "objects" / digest if digest else None
        if path is None or not path.is_file():
            abort(404)
        kind = kind or thumbnail_type(path)
        if not kind:
            abort(415)
        response = send_file(path, mimetype=kind, conditional=True, max_age=0, as_attachment=download,
                             download_name="video.mp4" if download else None)
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.cache_control.no_store = True
        response.cache_control.private = True
        if download:
            library_analytics.record_download_request(tx, work_id, response, "showcase", trusted_proxies)
        return media_bandwidth.measure(response, tx, work_id) if kind == "video/mp4" else response

    def roku_context(con, uid):
        row = get_showcase(con, uid)
        settings = state(row)
        if not roku_visible(con, row, settings):
            abort(404)
        canonical = roku_origin(public_url)
        if not canonical:
            abort(404)
        return settings, canonical

    def roku_entry(con, work, settings):
        if not work or not privacy.can_view_region(con, work["id"], trusted_proxies):
            return None
        if library_registration.active(con, "video", work["id"]):
            return None
        # A device does not arrive from an allowed embed site. Apply the existing
        # embed rules as well as public showcase and source privacy.
        allowed = content_policy(con, work, permits, settings, True, "", False)
        return allowed[0] if allowed else None

    @app.get("/showcases/tv/roku/<uid>.json")
    def showcase_roku(uid):
        with tx() as con:
            settings, canonical = roku_context(con, uid)
            works = library()
            entries = []
            for work_id in settings["videos"]:
                work = works.get(work_id)
                copy = roku_entry(con, work, settings)
                if not copy or not (root / "objects" / copy["sha256"]).is_file():
                    continue
                details = library_details.details_for(con, work)
                title = title_for(con, work)
                description = details.get("description") or title
                url = canonical + url_for("showcase_roku_media", uid=uid, work_id=work_id,
                                          digest=copy["sha256"], kind="video")
                content = dict(language=settings["roku_language"], videos=[dict(url=url, videoType="MP4")])
                duration = work.get("duration_seconds")
                if type(duration) in (int, float) and math.isfinite(duration) and duration > 0:
                    content["duration"] = math.ceil(duration)
                added = work.get("library_added_at")
                if isinstance(added, str) and added:
                    content["dateAdded"] = added
                entry = dict(id=work_id, title=title, shortDescription=description[:200], longDescription=description,
                             genres=settings["roku_genres"].split(", "), tags=details.get("tags", []), content=content)
                poster = selected_thumbnail(con, work)
                if poster:
                    path = root / "objects" / poster
                    if path.is_file() and thumbnail_type(path) in ("image/jpeg", "image/png"):
                        entry["thumbnail"] = canonical + url_for("showcase_roku_media", uid=uid, work_id=work_id,
                                                                 digest=poster, kind="poster")
                entries.append(entry)
        response = make_response(dict(providerName=settings["roku_provider"], language=settings["roku_language"],
                                      lastUpdated=datetime.now(timezone.utc).isoformat(), shortFormVideos=entries))
        response.cache_control.no_store = True
        response.headers["X-Robots-Tag"] = "noindex, nofollow"
        return response

    @app.get("/showcases/tv/roku/<uid>/<work_id>/<any(video,poster):kind>/<digest>")
    def showcase_roku_media(uid, work_id, kind, digest):
        with tx() as con:
            settings, _ = roku_context(con, uid)
            if work_id not in settings["videos"]:
                abort(404)
            work = library().get(work_id)
            copy = roku_entry(con, work, settings)
            if not copy:
                abort(404)
            current = selected_thumbnail(con, work) if kind == "poster" else copy["sha256"]
            if not current or current != digest:
                abort(404)
        return serve_file(work_id, digest, "video/mp4" if kind == "video" else None)
