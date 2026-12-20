"""Policy and scoped video sharing for the CuePorch library."""

import hashlib
from csv import Error as CSVError
from io import BytesIO
import hmac
import ipaddress
import json
import re
import secrets
import sqlite3
import time
from urllib.parse import urlencode, urlsplit

from flask import abort, make_response, render_template, request, send_file, url_for
from itsdangerous import BadSignature, URLSafeTimedSerializer
from werkzeug.security import check_password_hash, generate_password_hash

import library_peer_handoff
import library_protected_media as protected_media
import folder_slack_queue
import group_protected
import library_share
import library_embed
import library_appearance
import library_audio
import network_runtime
import library_sdr_quality
import projected_media
from library_languages import original_language, track_key, track_kind, tracks_for, viewer_tracks
import library_interactivity
import library_ratings
import library_upload_metadata
import library_registration
import library_analytics
import regional_availability
import safe_json
import library_salesforce_video_engagement as video_reports
import library_hubspot_media_events as media_events
from browser_account_security import json_mutation, private, same_origin, secure_site
import library_video_questions
import content_rating
import creator_blocks
import creator_private_mode
import viewer_locale
import stock_assets
import subtitles
import media_bandwidth
import public_search_metadata
from catalog import HDR_PREPARATION_FAILED, video_version_key
from library_thumbnail import selected_thumbnail, thumbnail_type
from media_tools import format_duration
from library_trash import hidden
from team_audit import note

SCHEMA = """
CREATE TABLE IF NOT EXISTS library_privacy(
 work TEXT PRIMARY KEY, settings TEXT NOT NULL, password_hash TEXT,
 revision TEXT NOT NULL, share_key TEXT, policy_role TEXT);
CREATE TABLE IF NOT EXISTS library_publication_time(
 work TEXT PRIMARY KEY, published_at REAL NOT NULL);
CREATE TABLE IF NOT EXISTS library_privacy_change(
 work TEXT PRIMARY KEY, settings TEXT NOT NULL, password_hash TEXT,
 revision TEXT NOT NULL, share_key TEXT, approval TEXT NOT NULL, listing TEXT,
 policy_role TEXT);
CREATE TABLE IF NOT EXISTS library_privacy_attempt(
 work TEXT NOT NULL, visitor TEXT NOT NULL, since REAL NOT NULL, attempts INTEGER NOT NULL,
 PRIMARY KEY(work,visitor));
CREATE TABLE IF NOT EXISTS library_upload_defaults(
 actor TEXT PRIMARY KEY, settings TEXT NOT NULL, password_hash TEXT);
CREATE TABLE IF NOT EXISTS library_email_gif(
 id TEXT PRIMARY KEY, work TEXT NOT NULL, version TEXT NOT NULL,
 start_ms INTEGER NOT NULL, end_ms INTEGER NOT NULL, bytes BLOB NOT NULL);
CREATE INDEX IF NOT EXISTS library_email_gif_work_version
 ON library_email_gif(work, version);
CREATE TABLE IF NOT EXISTS library_regional_availability(
 work TEXT PRIMARY KEY, policy TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS library_regional_availability_change(
 work TEXT PRIMARY KEY, policy TEXT NOT NULL, approval TEXT NOT NULL);
"""
MODES = {"private", "password", "unlisted", "public", "embed_only"}
DEFAULTS = dict(visibility="private", embed="disabled", domains=[], download=False)
DOMAIN_PATTERN = re.compile(r"[a-z0-9](?:[-a-z0-9]{0,61}[a-z0-9])?$")


def initialize(con):
    for table in ("library_privacy", "library_privacy_change"):
        columns = {row[1] for row in con.execute(f"PRAGMA table_info({table})")}
        if "policy_role" not in columns:
            con.execute(f"ALTER TABLE {table} ADD COLUMN policy_role TEXT")


def policy_role_for_actor(con, actor):
    if isinstance(actor, str) and actor.startswith("team:"):
        import team_accounts
        role = team_accounts.effective_role(con, actor[5:])
        if role is None:
            row = con.execute("SELECT role FROM team_member WHERE id=?", (actor[5:],)).fetchone()
            role = row["role"] if row else None
        if role in ("owner", "admin"):
            return "admin"
        if role in ("contributor", "contributor_plus", "viewer"):
            return role
    return "admin"


def _stored_policy_role(row):
    if row is None:
        return None
    try:
        return row["policy_role"]
    except (IndexError, KeyError):
        return None


def decode_settings(raw, default=None):
    settings = safe_json.loads(raw)
    if not isinstance(settings, dict):
        return default
    visibility = settings.get("visibility")
    if (
        not isinstance(visibility, str) or visibility not in MODES
        or settings.get("embed") not in ("disabled", "anywhere", "domains")
        or not isinstance(settings.get("domains"), list)
        or not all(isinstance(domain, str) for domain in settings["domains"])
        or type(settings.get("download")) is not bool
    ):
        return default
    return settings


def decode_region_policy(raw, default=None):
    policy = safe_json.loads(raw)
    if not isinstance(policy, dict):
        return default
    try:
        return regional_availability.validated(policy)
    except (TypeError, ValueError, KeyError):
        return default


def can_view_region(con, uid, proxies):
    row = con.execute(
        "SELECT policy FROM library_regional_availability WHERE work=?",
        (uid,),
    ).fetchone()
    if row is None:
        return True
    if not row[0]:
        return False
    policy = decode_region_policy(row[0])
    if not policy:
        return False
    try:
        return regional_availability.permits(policy, proxies)
    except (TypeError, ValueError, KeyError):
        return False


def playback(work):
    roles = ("sdr_playback", "playback", "original")
    if work.get("hdr_status") == HDR_PREPARATION_FAILED:
        roles = ("sdr_playback", "playback")
    return next(
        (
            item
            for role in roles
            for item in work["files"]
            if item["role"] == role and item["format"] == "mp4"
        ),
        None,
    )


def quality_rendition(work, role, format):
    if work.get("hdr_status") == HDR_PREPARATION_FAILED:
        return None
    originals = {item["sha256"] for item in work["files"] if item["role"] == "original"}
    return next((item for item in work["files"] if item["role"] == role
                 and item["format"] == format and item["sha256"] not in originals), None)


def hdr_playback(work):
    return quality_rendition(work, "hdr_playback", "webm")


def dolby_playback(work):
    return quality_rendition(work, "dolby_vision_playback", "mp4")


def normalize_domain(value):
    if not isinstance(value, str) or len(value) > 300:
        raise ValueError("Enter an embed domain such as example.org.")
    parts = urlsplit("//" + value.strip())
    if parts.path or parts.query or parts.fragment or parts.username or parts.password:
        raise ValueError("Enter embed domains without paths or credentials.")
    domain = (parts.hostname or "").rstrip(".").encode("idna").decode("ascii").lower()
    try:
        address = ipaddress.ip_address(domain)
        domain = f"[{address}]" if address.version == 6 else str(address)
    except ValueError:
        labels = domain.split(".")
        if (domain != "localhost" and len(labels) < 2) or not all(map(DOMAIN_PATTERN.fullmatch, labels)):
            raise ValueError("Enter an embed domain such as example.org.") from None
    return f"{domain}:{parts.port}" if parts.port is not None else domain


def requested_settings(body, previous_hash=None):
    if not isinstance(body, dict):
        abort(400)
    visibility = body.get("visibility")
    embed = body.get("embed")
    domains = body.get("domains", [])
    password = body.get("password", "")
    if password is None:
        password = ""
    download = body.get("download", False)
    if not isinstance(visibility, str) or visibility not in MODES:
        abort(400, "Choose a visibility setting.")
    if embed not in ("disabled", "anywhere", "domains"):
        abort(400, "Choose where the player may be embedded.")
    if not isinstance(domains, list) or len(domains) > 50 or type(download) is not bool:
        abort(400, "Use valid embed and download settings.")
    if not isinstance(password, str) or len(password) > 256:
        abort(400, "Enter a password of up to 256 characters.")
    if not password.strip():
        password = ""
    if visibility == "private":
        return DEFAULTS, None
    if visibility == "embed_only" and embed == "disabled":
        abort(400, "Choose at least one place to embed an embed-only video.")
    if embed == "domains":
        try:
            domains = sorted(set(map(normalize_domain, domains)))
        except (ValueError, UnicodeError):
            abort(400, "Use domain names such as example.org, with an optional port.")
        if not domains:
            abort(400, "Enter at least one allowed embed domain.")
    else:
        domains = []
    password_hash = None
    if visibility == "password":
        if not password and not previous_hash:
            abort(400, "Enter a password for viewers.")
        if previous_hash and (not password or check_password_hash(previous_hash, password)):
            password_hash = previous_hash
        else:
            password_hash = generate_password_hash(password)
    return dict(visibility=visibility, embed=embed, domains=domains, download=download), password_hash


def get_privacy(con, uid):
    return con.execute("SELECT * FROM library_privacy WHERE work=?", (uid,)).fetchone()


def current_settings(con, uid):
    row = get_privacy(con, uid)
    if not row:
        return DEFAULTS
    settings = decode_settings(row["settings"])
    return settings if settings is not None else DEFAULTS


def try_password(con, operator, uid, value, password_hash):
    if not password_hash or not value or len(value) > 256:
        return False
    visitor = hmac.new(operator.encode(), network_runtime.client_ip().encode(), hashlib.sha256).hexdigest()
    now = time.time()
    con.execute("DELETE FROM library_privacy_attempt WHERE since<=?", (now - 60,))
    attempt = con.execute(
        "SELECT attempts FROM library_privacy_attempt WHERE work=? AND visitor=?", (uid, visitor)
    ).fetchone()
    if attempt and attempt["attempts"] >= 8:
        abort(429, "Wait a minute before trying again.")
    con.execute("""INSERT INTO library_privacy_attempt VALUES(?,?,?,1) ON CONFLICT(work,visitor)
                   DO UPDATE SET attempts=attempts+1""", (uid, visitor, now))
    return check_password_hash(password_hash, value)


def manages_sharing(con, uid):
    return protected_media.managed(con, uid) or region_managed(con, uid) or con.execute(
        "SELECT 1 FROM library_privacy WHERE work=? UNION ALL "
        "SELECT 1 FROM library_privacy_change WHERE work=? UNION ALL "
        "SELECT 1 FROM library_peer_handoff WHERE work=? LIMIT 1", (uid, uid, uid),
    ).fetchone() is not None


def region_managed(con, uid):
    return con.execute(
        "SELECT 1 FROM library_regional_availability WHERE work=? UNION ALL "
        "SELECT 1 FROM library_regional_availability_change WHERE work=? LIMIT 1",
        (uid, uid),
    ).fetchone() is not None


def _apply_region_pending(con):
    regions = con.execute(
        """SELECT c.*, a.status AS approval_status
           FROM library_regional_availability_change c JOIN action a ON a.id=c.approval"""
    ).fetchall()
    for row in regions:
        uid, approval = row["work"], row["approval"]
        if row["approval_status"] == "rejected":
            con.execute("DELETE FROM library_regional_availability_change WHERE work=? AND approval=?", (uid, approval))
            continue
        if row["approval_status"] != "eligible":
            continue
        policy = decode_region_policy(row["policy"])
        if policy is None:
            con.execute("UPDATE action SET status='rejected',decision='invalid' WHERE id=? AND status='eligible'", (approval,))
            con.execute("DELETE FROM library_regional_availability_change WHERE work=? AND approval=?", (uid, approval))
            continue
        if policy.get("mode") != "anywhere":
            if con.execute(
                "SELECT 1 FROM publication_job WHERE work=? AND want_public=1 AND status IN ('queued','waiting','processing') LIMIT 1",
                (uid,),
            ).fetchone():
                continue
            video = library_peer_handoff.managed_route(con, uid)
            if video is False:
                continue
            if video:
                library_peer_handoff.request_handoff(con, uid, video)
            current = library_peer_handoff.get(con, uid)
            if current and current["state"] == "pending":
                continue
            con.execute(
                """INSERT INTO library_regional_availability(work,policy) VALUES(?,?)
                   ON CONFLICT(work) DO UPDATE SET policy=excluded.policy""",
                (uid, json.dumps(policy, sort_keys=True)),
            )
        else:
            con.execute("DELETE FROM library_regional_availability WHERE work=?", (uid,))
        con.execute("DELETE FROM library_regional_availability_change WHERE work=? AND approval=?", (uid, approval))


def apply_pending(con):
    rows = con.execute(
        """SELECT p.*, a.status AS publication_status, c.status AS catalog_status
           FROM library_privacy_change p JOIN action a ON a.id=p.approval
           LEFT JOIN action c ON c.id=p.listing
           WHERE NOT EXISTS (SELECT 1 FROM library_peer_handoff h
               WHERE h.work=p.work AND h.state='pending')"""
    ).fetchall()
    for row in rows:
        if protected_route(con, row["work"]):
            cancel_pending(con, row)
            continue
        statuses = (row["publication_status"], row["catalog_status"])
        if statuses in (("eligible", None), ("eligible", "eligible")):
            save(con, row["work"], row["settings"], row["password_hash"], row["revision"],
                 row["share_key"], _stored_policy_role(row))
        elif "rejected" not in statuses:
            continue
        cancel_pending(con, row)
    _apply_region_pending(con)


def save(con, uid, settings, password_hash, revision, share_key, policy_role=None):
    choices = decode_settings(settings)
    if choices is None:
        choices = DEFAULTS.copy()
        settings = json.dumps(choices)
    if choices["visibility"] == "public" and creator_private_mode.restricted(con, uid):
        choices["visibility"] = "embed_only"
        settings = json.dumps(choices)
    previous = get_privacy(con, uid)
    if policy_role is None:
        policy_role = _stored_policy_role(previous)
    prior_settings = decode_settings(previous["settings"], DEFAULTS) if previous else DEFAULTS
    prior_password = previous["password_hash"] if previous else None
    con.execute(
        """INSERT INTO library_privacy(work,settings,password_hash,revision,share_key,policy_role)
           VALUES(?,?,?,?,?,?) ON CONFLICT(work) DO UPDATE SET
           settings=excluded.settings,password_hash=excluded.password_hash,
           revision=excluded.revision,share_key=excluded.share_key,
           policy_role=excluded.policy_role""",
        (uid, settings, password_hash, revision, share_key, policy_role),
    )
    if choices["visibility"] == "public":
        con.execute("INSERT OR IGNORE INTO library_publication_time VALUES(?,?)", (uid, time.time()))
    else:
        con.execute("DELETE FROM library_publication_time WHERE work=?", (uid,))
    if prior_settings != choices or prior_password != password_hash:
        folder_slack_queue.enqueue(con, uid, "privacy")


def cancel_pending(con, row):
    con.execute(
        "UPDATE action SET status='rejected',decision='superseded' WHERE id IN (?,?) AND status='waiting'",
        (row["approval"], row["listing"]),
    )
    con.execute("DELETE FROM library_privacy_change WHERE work=?", (row["work"],))


def withdraw_creator_publication(con, member):
    rows = con.execute("""SELECT o.work FROM team_owned_work o WHERE o.member=? AND NOT EXISTS (
        SELECT 1 FROM route r WHERE r.slug=o.work AND r.public_record=1)""", (member,)).fetchall()
    for (uid,) in rows:
        routes = con.execute("""SELECT p.kind,p.action_id FROM pending_route p JOIN action a ON a.id=p.action_id
            WHERE p.slug=? AND COALESCE(json_extract(a.payload,'$.public_record'),0)=0""", (uid,)).fetchall()
        for kind, action_id in routes:
            con.execute("""UPDATE action SET status='rejected',decision='superseded'
                WHERE id=? AND status='waiting'""", (action_id,))
            con.execute("DELETE FROM pending_route WHERE kind=? AND slug=?", (kind, uid))
        pending = con.execute("SELECT * FROM library_privacy_change WHERE work=?", (uid,)).fetchone()
        pending_settings = decode_settings(pending["settings"]) if pending else None
        if pending_settings and pending_settings["visibility"] == "public":
            cancel_pending(con, pending)
        row = get_privacy(con, uid)
        row_settings = decode_settings(row["settings"]) if row else None
        if row_settings and row_settings["visibility"] in ("public", "password", "unlisted"):
            # Rotate old Watch grants and persist the public-to-embed-only transition.
            save(con, uid, row["settings"], row["password_hash"], secrets.token_hex(16), row["share_key"])
        elif row is None and con.execute("SELECT 1 FROM route WHERE kind='work' AND slug=?", (uid,)).fetchone():
            # Retain the archived hosted route while preventing fallback to it.
            save(con, uid, json.dumps(DEFAULTS), None, secrets.token_hex(16), None)


def share_paths(uid, row, private_mode=False):
    settings = decode_settings(row["settings"], DEFAULTS)
    mode = settings["visibility"]
    embed = settings.get("embed")
    query = "?" + urlencode({"key": row["share_key"]}) if row["share_key"] else ""
    return {
        "watch": f"/watch/work/{uid}{query}" if not private_mode and mode in {"public", "password", "unlisted"} else None,
        "embed_url": f"/embed/work/{uid}{query}" if embed in ("anywhere", "domains") else None,
    }


def allowed_ancestor(referrer, domains):
    try:
        parsed = urlsplit(referrer)
        if parsed.scheme not in {"https", "http"} or not parsed.hostname:
            return False
        for value in domains:
            rule = urlsplit("//" + value)
            host = parsed.hostname.lower().rstrip(".")
            if host == rule.hostname or (
                domain_has_subdomains(rule.hostname) and host.endswith("." + rule.hostname)
            ):
                if rule.port is None or rule.port == parsed.port:
                    return True
    except ValueError:
        return False
    return False


def frame_policy(domains):
    sources = []
    for rule in domains:
        url = urlsplit("//" + rule)
        host = rule if url.port is not None else rule + ":*"
        sources.extend(("https://" + host, "http://" + host))
        if domain_has_subdomains(url.hostname):
            sources.extend(("https://*." + host, "http://*." + host))
    return " ".join(sources)


def domain_has_subdomains(host):
    return "." in host and not re.fullmatch(r"\d+(?:\.\d+){3}", host)


def blocked(con, uid):
    return hidden(con, "work", uid) or con.execute(
        "SELECT 1 FROM case_hold WHERE work=? AND active=1", (uid,)
    ).fetchone() is not None


def protected_route(con, uid):
    return con.execute(
        "SELECT 1 FROM route WHERE slug=? AND public_record=1", (uid,)
    ).fetchone() is not None


def unrestricted_for_search(con, uid):
    return (not region_managed(con, uid) and not protected_media.managed(con, uid)
            and not library_registration.active(con, "video", uid))


def public_embed_eligible(con, work, permits, *, publisher=None):
    if work is None or playback(work) is None:
        return False
    uid = work["id"]
    row = get_privacy(con, uid)
    if row is None:
        return False
    if (blocked(con, uid) or protected_route(con, uid) or protected_media.managed(con, uid)
            or creator_private_mode.restricted(con, uid)):
        return False
    handoff = library_peer_handoff.get(con, uid)
    if handoff and handoff["state"] == "pending":
        return False
    if library_registration.active(con, "video", uid):
        return False
    settings = decode_settings(row["settings"])
    if settings is None:
        return False
    embed = settings.get("embed")
    if settings.get("visibility") != "public" or not (
        embed == "anywhere" or embed == "domains" and publisher and allowed_ancestor(publisher, settings["domains"])
    ):
        return False
    if not permits(work, settings):
        return False
    return True


def public_oembed_eligible(con, work, permits):
    return public_embed_eligible(con, work, permits)


def operator_sharing(con, work, permits):
    uid = work["id"]
    row = get_privacy(con, uid)
    settings = decode_settings(row["settings"]) if row is not None else None
    handoff = library_peer_handoff.get(con, uid)
    if (row is None or settings is None or protected_route(con, uid) or blocked(con, uid)
            or (handoff and handoff["state"] == "pending")
            or not permits(work, settings)):
        return dict(watch=None, embed_url=None), None
    return share_paths(uid, row, creator_private_mode.restricted(con, uid)), row["share_key"]


def editable(work):
    return (work["provider"] in ("cueporch-upload", "cueporch-live-recording", "cueporch-timeline")
            and playback(work) is not None)


def actor_upload_defaults(con, actor):
    row = con.execute(
        "SELECT settings,password_hash FROM library_upload_defaults WHERE actor=?", (actor,)
    ).fetchone()
    if row:
        settings = safe_json.loads(row["settings"])
        if not isinstance(settings, dict):
            return DEFAULTS.copy(), row["password_hash"], {}
        metadata = settings.pop(library_upload_metadata.FIELD, {})
        if not isinstance(metadata, dict):
            metadata = {}
        validated = decode_settings(json.dumps(settings))
        if validated is None:
            return DEFAULTS.copy(), row["password_hash"], metadata
        return validated, row["password_hash"], metadata
    try:
        import unified_presets
        fallback = unified_presets.upload_workspace_default(con, actor)
        password_hash = unified_presets.upload_workspace_password_hash(con, actor)
    except sqlite3.OperationalError:
        fallback, password_hash = None, None
    if fallback is not None:
        settings = DEFAULTS | {
            key: fallback.get(key, default) for key, default in DEFAULTS.items()
        }
        metadata = fallback.get(library_upload_metadata.FIELD, {})
        return settings, password_hash, metadata if isinstance(metadata, dict) else {}
    return DEFAULTS.copy(), None, {}


def save_upload_defaults(con, actor, body, enforce_sharing):
    current, previous_hash, metadata = actor_upload_defaults(con, actor)
    if not isinstance(body, dict):
        abort(400)
    if body.keys() == {library_upload_metadata.FIELD}:
        settings, password_hash = current, previous_hash
    else:
        settings, password_hash = requested_settings(body, previous_hash)
        enforce_sharing(con, settings=settings, prior=current)
    if library_upload_metadata.FIELD in body:
        metadata = library_upload_metadata.validate(body[library_upload_metadata.FIELD], con)
    record = settings | {library_upload_metadata.FIELD: metadata} if metadata else settings
    con.execute("""INSERT INTO library_upload_defaults VALUES(?,?,?) ON CONFLICT(actor) DO UPDATE SET
                   settings=excluded.settings,password_hash=excluded.password_hash""",
                (actor, json.dumps(record), password_hash))
    return settings, password_hash, metadata


def apply_settings(con, action, work, settings, password_hash, *, source=None, actor=None, policy_role=None):
    uid = work["id"]
    if policy_role is None:
        policy_role = policy_role_for_actor(con, actor)
    if settings["visibility"] == "public" and creator_private_mode.restricted(con, uid):
        settings = settings | {"visibility": "embed_only"}
    row = get_privacy(con, uid)
    pending = con.execute("SELECT * FROM library_privacy_change WHERE work=?", (uid,)).fetchone()
    previous = decode_settings(row["settings"], DEFAULTS) if row else DEFAULTS
    if pending:
        cancel_pending(con, pending)
    if settings == previous and password_hash == (row["password_hash"] if row else None):
        return
    revision = secrets.token_hex(16)
    share_key = None
    if settings["visibility"] == "unlisted":
        share_key = row["share_key"] if row and row["share_key"] else secrets.token_urlsafe(24)
    encoded = json.dumps(settings)
    if settings["visibility"] == "private":
        save(con, uid, encoded, password_hash, revision, share_key, policy_role)
        return
    approval = f"library-share-{revision}"
    listing = approval + "-catalog" if settings["visibility"] == "public" else None
    payload = dict(work=uid, title=work["title"], visibility=settings["visibility"])
    if source:
        payload["source"] = source
    action(con, approval, "publication", payload)
    if listing:
        action(con, listing, "catalog", payload)
    con.execute(
        """INSERT INTO library_privacy_change(work,settings,password_hash,revision,share_key,approval,listing,policy_role)
           VALUES(?,?,?,?,?,?,?,?)""",
        (uid, encoded, password_hash, revision, share_key, approval, listing, policy_role),
    )


def register(app, tx, staff, action, read_works, root, title_for, operator, permits, details_for, creator_for_work,
             operator_name, authorize_editor, sharing_access, enforce_sharing, viewing_preferences, team_origin,
             questions_enabled, *, hubspot, hubspot_origins, current_viewer, protected_owner, protection, editor_actor,
             team_member=None):
    serializer = URLSafeTimedSerializer(operator, salt="cueporch-library-view")
    hdr_serializer = URLSafeTimedSerializer(operator, salt="cueporch-library-hdr-view")
    sdr_serializer = URLSafeTimedSerializer(operator, salt="cueporch-library-sdr-view")
    embed_form = URLSafeTimedSerializer(operator, salt="cueporch-library-embed-unlock")
    embed_switch = URLSafeTimedSerializer(operator, salt="cueporch-library-embed-switch")
    rating_serializer = URLSafeTimedSerializer(operator, salt="cueporch-library-rating")
    registration_serializer = URLSafeTimedSerializer(operator, salt="cueporch-library-registration")
    analytics_serializer = URLSafeTimedSerializer(operator, salt="cueporch-library-analytics")
    viewer_key = operator.encode("utf-8")
    analytics_proxies = library_analytics.configured_proxies()
    regional_proxies = frozenset(analytics_proxies)

    def find_work(uid):
        return next((work for work in read_works() if work["id"] == uid), None)

    def protected_source(con, uid, cut=None):
        work = find_work(uid)
        if (not work or blocked(con, uid) or protected_route(con, uid)
                or not (editable(work) or work.get("provider") == "vimeo")
                or work.get("asset_type", "video") != "video"):
            return None
        if cut is not None:
            if video_version_key(work) == cut:
                return None
            work = next((item for item in work.get("versions_history", []) if video_version_key(item) == cut), None)
        file = playback(work) if work else None
        return file["sha256"] if file and protected_media.DIGEST.fullmatch(file["sha256"]) else None

    protection.register_control(app, protected_source, protected_owner)

    @app.route("/api/library/upload-defaults", methods=["GET", "PUT"])
    def upload_defaults():
        actor = staff()
        with tx() as con:
            if request.method == "PUT":
                settings, password, metadata = save_upload_defaults(con, actor, request.get_json(), enforce_sharing)
                try:
                    import unified_presets
                    unified_presets.sync_from_legacy(con, actor)
                except sqlite3.OperationalError:
                    pass
            else:
                settings, password, metadata = actor_upload_defaults(con, actor)
            allowed = sharing_access(con)
            presets = library_upload_metadata.appearance_presets(con)
        return dict(**settings, upload_metadata=metadata, has_password=bool(password), allowed=allowed, appearance_presets=presets)

    def note_privacy(con, actor, uid, previous, settings):
        changes = {key: settings[key] for key in ("visibility", "embed", "download")
                   if settings[key] != previous[key]}
        if changes:
            note(con, actor, "video_privacy_requested", uid, json.dumps(changes, sort_keys=True))

    @app.put("/api/library/privacy")
    def bulk_privacy():
        request.max_content_length = 2 * 1024 * 1024
        body = request.get_json()
        ids = body.get("works") if isinstance(body, dict) else None
        if not isinstance(ids, list) or not ids or any(not isinstance(uid, str) for uid in ids):
            abort(400, "Select videos to update.")
        settings, password_hash = requested_settings(body)
        members = list(dict.fromkeys(ids))
        selected = set(members)
        with tx() as con:
            actor = operator_name(con)
            team_editor = not actor
            if team_editor:
                member = team_member(con) if team_member else None
                if not member:
                    abort(403)
                for uid in members:
                    authorize_editor(con, uid, capability="publish")
                actor = editor_actor(con)
            works = [work for work in read_works() if work["id"] in selected]
            if len(works) != len(selected) or any(hidden(con, "work", uid) for uid in selected):
                abort(404, "A selected work no longer exists.")
            if any(not editable(work) for work in works) or any(protected_route(con, uid) for uid in selected):
                abort(409, "Select Library videos that can use these privacy settings.")
            for work in works:
                uid = work["id"]
                previous = current_settings(con, uid)
                enforce_sharing(con, settings=settings, prior=previous, work=uid)
                apply_settings(con, action, work, settings, password_hash, actor=actor)
                note_privacy(con, actor, uid, DEFAULTS | (previous or {}), settings)
            apply_pending(con)
            waiting = {row[0] for row in con.execute("SELECT work FROM library_privacy_change")}
        return dict(updated=len(selected - waiting), pending=len(selected & waiting))

    @app.route("/api/library/work/<uid>/privacy", methods=["GET", "PUT"])
    def privacy(uid):
        body = request.get_json() if request.method == "PUT" else None
        with tx() as con:
            actor = operator_name(con)
            team_editor = not actor
            if team_editor and not authorize_editor(
                    con, uid, capability="publish" if request.method == "PUT" else "details"):
                abort(403)
            work = find_work(uid)
            if not work or hidden(con, "work", uid):
                abort(404)
            if not editable(work):
                abort(409, "Choose a Library upload or a retained broadcast recording.")
            if protected_route(con, uid):
                abort(409, "This institution has designated the video as a public record.")
            row = get_privacy(con, uid)
            allowed = sharing_access(con, work=uid)
            previous = decode_settings(row["settings"], DEFAULTS) if row else DEFAULTS
            if team_editor and (allowed["modes"] == ["private"] or previous["visibility"] not in allowed["modes"]):
                abort(403, "This video’s sharing is managed by your workspace administrators.")
            if request.method == "PUT":
                settings, password_hash = requested_settings(body, row["password_hash"] if row else None)
                enforce_sharing(con, settings=settings, prior=previous, work=uid)
                apply_settings(con, action, work, settings, password_hash,
                               actor=actor or editor_actor(con))
                apply_pending(con)
                note_privacy(con, actor or editor_actor(con), uid, DEFAULTS | previous, settings)
                row = get_privacy(con, uid)
            pending = con.execute("SELECT * FROM library_privacy_change WHERE work=?", (uid,)).fetchone()
            private_mode = creator_private_mode.restricted(con, uid)
            paths = share_paths(uid, row, private_mode) if row else dict(watch=None, embed_url=None)
            row_settings = decode_settings(row["settings"], DEFAULTS) if row else DEFAULTS
        return dict(
            **row_settings,
            **paths,
            has_password=bool(row and row["password_hash"]),
            pending=decode_settings(pending["settings"]) if pending else None,
            private_mode=private_mode,
            allowed=allowed,
        )

    @app.get("/operator/videos/<uuid:work>/regions")
    def video_regions(work):
        return render_template("video_regions.html", work=str(work), team=request.args.get("team") == "1")


    def _region_target(con, uid):
        team_editor = not operator_name(con)
        if team_editor and not authorize_editor(con, uid, capability="publish"):
            abort(403)
        if team_editor:
            modes = sharing_access(con, work=uid)["modes"]
            if modes == ["private"] or current_settings(con, uid)["visibility"] not in modes:
                abort(403)
        work = find_work(uid)
        if not work or hidden(con, "work", uid):
            abort(404)
        managed_video = library_peer_handoff.managed_route(con, uid)
        retained = bool(operator_name(con) and work.get("provider") == "vimeo" and playback(work) is not None)
        if not (editable(work) or retained):
            abort(409, "Choose a Library upload or a retained broadcast recording.")
        if protected_route(con, uid) or managed_video is False:
            abort(409, "This video cannot use regional sharing rules.")
        return work

    @app.route("/api/library/work/<uid>/regions", methods=["GET", "PUT"])
    def regions(uid):
        body = request.get_json() if request.method == "PUT" else None
        waiting_flag = False
        with tx() as con:
            work = _region_target(con, uid)
            if request.method == "PUT":
                if not isinstance(body, dict):
                    abort(400)
                try:
                    policy = regional_availability.validated(dict(mode=body.get("mode"), areas=body.get("areas", [])))
                except (TypeError, ValueError, KeyError):
                    abort(400)
                if policy.get("mode") != "anywhere" and not regional_proxies:
                    abort(400, "Regional sharing requires a configured proxy.")
                if policy.get("mode") != "anywhere" and con.execute(
                    "SELECT 1 FROM publication_job WHERE work=? AND want_public=1 AND status IN ('queued','waiting','processing') LIMIT 1",
                    (uid,),
                ).fetchone():
                    abort(409, "Complete pending publication before changing regional rights.")
                old = con.execute("SELECT approval FROM library_regional_availability_change WHERE work=?", (uid,)).fetchone()
                if old:
                    con.execute(
                        "UPDATE action SET status='rejected',decision='superseded' WHERE id=? AND status IN ('waiting','eligible')",
                        (old["approval"],),
                    )
                    con.execute("DELETE FROM library_regional_availability_change WHERE work=?", (uid,))
                approval = f"library-regions-{secrets.token_hex(16)}"
                action(con, approval, "publication", dict(work=uid, title=work["title"], regional=policy))
                con.execute(
                    "INSERT INTO library_regional_availability_change(work,policy,approval) VALUES(?,?,?)",
                    (uid, json.dumps(policy, sort_keys=True), approval),
                )
                apply_pending(con)
                waiting = con.execute("SELECT approval FROM library_regional_availability_change WHERE work=?", (uid,)).fetchone()
                if waiting:
                    status = con.execute("SELECT status FROM action WHERE id=?", (waiting["approval"],)).fetchone()
                    if status and status[0] == "eligible":
                        waiting_flag = True
            current = con.execute("SELECT policy FROM library_regional_availability WHERE work=?", (uid,)).fetchone()
            pending = con.execute("SELECT policy FROM library_regional_availability_change WHERE work=?", (uid,)).fetchone()
            current_policy = decode_region_policy(current["policy"]) if current else regional_availability.DEFAULT
            if current is not None and current_policy is None:
                abort(409, "The saved regional policy is corrupt.")
            result = dict(
                current=current_policy,
                pending=decode_region_policy(pending["policy"]) if pending else None,
            )
            if waiting_flag:
                result["waiting"] = "managed_handoff"
        if waiting_flag:
            return result, 202
        return result

    @app.post("/api/library/work/<uid>/regions/import")
    def regions_import(uid):
        request.max_content_length = regional_availability.MAX_BYTES * 3
        with tx() as con:
            _region_target(con, uid)
        try:
            return regional_availability.import_body(request.get_json())
        except (CSVError, ValueError) as error:
            abort(422, str(error))

    @app.get("/api/library/work/<uid>/regions/export")
    def regions_export(uid):
        with tx() as con:
            _region_target(con, uid)
            current = con.execute("SELECT policy FROM library_regional_availability WHERE work=?", (uid,)).fetchone()
            policy = decode_region_policy(current["policy"]) if current else regional_availability.DEFAULT
            if policy is None:
                abort(409, "The saved regional policy is corrupt.")
            response = make_response(regional_availability.csv_text(policy))
        response.mimetype = "text/csv"
        response.headers["Content-Disposition"] = 'attachment; filename="cueporch-work-regions.csv"'
        response.headers["Cache-Control"] = "no-store"
        return response

    def group_asset_eligible(con, work, row):
        uid = work["id"]
        if (row is None or not row["password_hash"] or blocked(con, uid) or protected_route(con, uid)
                or creator_private_mode.restricted(con, uid)):
            return False
        handoff = library_peer_handoff.get(con, uid)
        if handoff and handoff["state"] == "pending":
            return False
        settings = decode_settings(row["settings"])
        return (settings is not None and settings["visibility"] == "password" and playback(work) is not None
                and permits(work, settings))

    def protected_group_entries(con, group, uid=None):
        grants = {row["work"] for row in group_protected.available(con, group["id"])}
        if uid is not None:
            grants.intersection_update((uid,))
        if not grants:
            return {}
        entries = {}
        for work in read_works():
            work_uid = work["id"]
            if work_uid not in grants or not group_asset_eligible(con, work, get_privacy(con, work_uid)):
                continue
            details = details_for(con, work)
            entries[("work", work_uid)] = dict(
                kind="work", slug=work_uid, title=title_for(con, work), categories=details["categories"],
                rating=details["rating"], content=details["content"],
                allow_viewer_collections=details["allow_viewer_collections"],
                watch=url_for("protected_group_watch", group_slug=group["slug"], uid=work_uid),
                image=None, cover=None, added="",
            )
        return entries

    app.extensions["protected_group_entries"] = protected_group_entries

    @app.route("/api/library/work/<uid>/group-playback", methods=("GET", "POST"))
    def publisher_group_playback(uid):
        with tx() as con:
            actor = operator_name(con)
            if not actor and not authorize_editor(con, uid, capability="publish"):
                abort(403)
            if actor and actor.startswith("team:"):
                secure = secure_site(team_origin)
                same_origin(secure)
                body = json_mutation(secure, "X-CuePorch-Team") if request.method == "POST" else None
            else:
                body = request.get_json() if request.method == "POST" else None
            work = find_work(uid)
            if not work or hidden(con, "work", uid):
                abort(404)
            row = get_privacy(con, uid)
            settings = decode_settings(row["settings"], DEFAULTS) if row else DEFAULTS
            can_grant = group_asset_eligible(con, work, row) and "password" in sharing_access(con, work=uid)["modes"]
            if request.method == "POST":
                if (not isinstance(body, dict) or not isinstance(body.get("group"), str)
                        or not re.fullmatch(r"[a-z0-9][a-z0-9-]{1,62}[a-z0-9]", body["group"])
                        or not isinstance(body.get("allowed"), bool)):
                    abort(400, "Choose a community group and whether to allow access.")
                if body["allowed"]:
                    if not can_grant:
                        abort(409, "Save an eligible password-protected video before granting group access.")
                    if con.execute("SELECT 1 FROM library_privacy_change WHERE work=?", (uid,)).fetchone():
                        abort(409, "Resolve the pending privacy change first.")
                    enforce_sharing(con, settings=settings, prior=settings, work=uid)
                group_protected.update_grant(con, uid, row, body, action)
            return private(group_protected.group_grants_state(con, uid, row, can_grant))

    def email_preview_eligible(con, work):
        return (public_oembed_eligible(con, work, permits)
                and not content_rating.filtered({"mode": "hide_mature"}, details_for(con, work)))

    @app.route("/email-preview/<uid>/poster", methods=["GET"])
    def email_preview_poster(uid):
        def deny(status=404):
            response = make_response("", status)
            response.cache_control.no_store = True
            return response
        with tx() as con:
            work = find_work(uid)
            if not can_view_region(con, uid, regional_proxies):
                return deny()
            if not email_preview_eligible(con, work):
                return deny()
            thumbnail = selected_thumbnail(con, work)
        if not thumbnail:
            return deny()
        path = root / "objects" / thumbnail
        if not path.is_file():
            return deny()
        kind = thumbnail_type(path)
        if not kind:
            return deny()
        response = send_file(path, mimetype=kind)
        response.cache_control.no_store = True
        response.headers["X-Content-Type-Options"] = "nosniff"
        return response

    @app.route("/email-preview/<uid>/gif/<gid>", methods=["GET", "HEAD"])
    def email_preview_gif(uid, gid):
        def deny(status=404):
            response = make_response("", status)
            response.cache_control.no_store = True
            return response
        with tx() as con:
            work = find_work(uid)
            if not can_view_region(con, uid, regional_proxies):
                return deny()
            if not email_preview_eligible(con, work):
                return deny()
            row = con.execute(
                "SELECT version,start_ms,end_ms,bytes FROM library_email_gif WHERE id=? AND work=?",
                (gid, uid),
            ).fetchone()
            if row is None or row[0] != video_version_key(work) or not row[3]:
                return deny()
            data = row[3]
        download = request.args.get("download") == "1"
        response = send_file(
            BytesIO(data), mimetype="image/gif", max_age=0,
            as_attachment=download, download_name="cueporch-email-preview.gif",
        )
        response.cache_control.no_store = True
        response.headers["X-Content-Type-Options"] = "nosniff"
        return response

    @app.get("/api/public/oembed")
    def public_oembed():
        canonical_origin = network_runtime.public_origin(team_origin)
        oembed_origin = canonical_origin if (team_origin != "Unknown" or canonical_origin.startswith("https://")) else "Unknown"
        parsed = library_embed.parse_oembed_url(oembed_origin, request.args.get("url"))
        if parsed is None or oembed_origin == "Unknown":
            abort(404)
        if request.args.get("format", "json") != "json":
            abort(501)
        def _dim(name):
            v = request.args.get(name)
            if v is None:
                return None
            if not re.fullmatch(r"[1-9][0-9]{0,4}", v, re.ASCII):
                abort(400)
            return int(v)
        maxwidth = _dim("maxwidth")
        maxheight = _dim("maxheight")
        uid, start = parsed
        with tx() as con:
            work = find_work(uid)
            if not can_view_region(con, uid, regional_proxies):
                abort(404)
            if not public_oembed_eligible(con, work, permits):
                abort(404)
            body = library_embed.oembed_video(oembed_origin, uid, title_for(con, work), start, maxwidth, maxheight)
        response = make_response(body)
        response.cache_control.no_store = True
        return response

    def switch_eligible(con, work, publisher):
        return (publisher != "Unknown" and public_embed_eligible(con, work, permits, publisher=publisher)
                and can_view_region(con, work["id"], regional_proxies)
                and (root / "objects" / playback(work)["sha256"]).is_file())

    def migrated_player_work(identity):
        matches = [work for work in read_works() if work["provider"] == "vimeo" and work.get("source_id") == identity]
        return matches[0] if len(matches) == 1 else None

    @app.get("/embed/vimeo/<identity>")
    def embedded_migrated_id(identity):
        if not re.fullmatch(r"[1-9][0-9]{0,19}", identity):
            abort(404)
        work = migrated_player_work(identity)
        with tx() as con:
            if not switch_eligible(con, work, library_analytics.source_origin(request.referrer)):
                abort(404)
        return watch(work["id"], True, request.headers.get("Sec-Fetch-Dest") in ("iframe", "frame"))

    @app.post("/api/player/load-video")
    def resolve_player_video():
        request.max_content_length = 4096
        body = json_mutation(secure_site(team_origin), "X-CuePorch-Player")
        identity, token = body.get("id"), body.get("grant")
        if not isinstance(identity, str) or not isinstance(token, str):
            abort(404)
        try:
            uid, revision, digest, publisher = embed_switch.loads(token, max_age=4 * 3600)
        except (BadSignature, ValueError):
            abort(404)
        if publisher != body.get("publisher"):
            abort(404)
        with tx() as con:
            current = find_work(uid)
            row = get_privacy(con, uid)
            if (not row or row["revision"] != revision or not switch_eligible(con, current, publisher)
                    or playback(current)["sha256"] != digest):
                abort(404)
            if library_embed.WORK_ID.fullmatch(identity):
                target = find_work(identity)
            elif re.fullmatch(r"[1-9][0-9]{0,19}", identity):
                target = migrated_player_work(identity)
            else:
                abort(404)
            if not switch_eligible(con, target, publisher):
                abort(404)
            return private({"path": url_for("embed_watch", kind="work", slug=target["id"])})

    def watch(uid, embed, frame, alias_slug=None, group_slug=None):
        with tx() as con:
            alias = library_share.resolve(con, alias_slug) if alias_slug is not None else None
            if alias is not None:
                uid = alias["work"]
            mode_state = creator_private_mode.work_state(con, uid)
            private_mode = mode_state and mode_state["enabled"]
            if private_mode and not embed:
                abort(404)
            if not can_view_region(con, uid, regional_proxies):
                abort(404)
            row = get_privacy(con, uid)
            protection_row = protected_media.current(con, uid)
            if protection_row and embed:
                abort(404)
            handoff = library_peer_handoff.get(con, uid)
            if handoff and handoff["state"] == "pending":
                abort(404)
            if row is None or protected_route(con, uid):
                if alias is not None or group_slug is not None or private_mode:
                    abort(404)
                return None
            if blocked(con, uid):
                abort(404)
            group_scope = None
            if group_slug is not None:
                group = con.execute("SELECT id FROM audience_group WHERE slug=?", (group_slug,)).fetchone()
                if not group:
                    abort(404)
                viewer = current_viewer(con, required=False)
                group_scope = group_protected.scope(con, group["id"], uid, viewer["id"] if viewer else None)
                if group_scope is None:
                    abort(404)
            settings = decode_settings(row["settings"])
            if settings is None:
                abort(404)
            mode = settings["visibility"]
            if mode == "private" or (mode == "embed_only" and not embed):
                abort(404)
            key = request.args.get("key", "")
            if mode == "unlisted" and not hmac.compare_digest(key.encode(), row["share_key"].encode()):
                abort(404)
            ancestors = "'none'"
            unlock_token = ""
            if embed:
                if not frame or settings["embed"] == "disabled":
                    abort(404)
                ancestors = "*"
                if settings["embed"] == "domains":
                    if request.method == "POST":
                        try:
                            prior_frame = embed_form.loads(request.form.get("frame", ""), max_age=1200)
                        except BadSignature:
                            abort(403, "Open this video's player again.")
                        if prior_frame != [uid, row["revision"]]:
                            abort(403, "Open this video's player again.")
                    elif not allowed_ancestor(request.referrer or "", settings["domains"]):
                        abort(403, "Embedding is disabled on this site.")
                    unlock_token = embed_form.dumps([uid, row["revision"]])
                    ancestors = frame_policy(settings["domains"])
            work = find_work(uid)
            video = playback(work) if work else None
            if video is None or not permits(work, settings):
                abort(404)
            preferences = {} if embed else viewing_preferences(con)
            if (mode == "public" or group_scope is not None) and not embed and request.method in ("GET", "HEAD"):
                notice = content_rating.screening_notice(title_for(con, work), preferences,
                                                         details_for(con, work))
                if notice is not None:
                    return notice
            form = library_registration.active(con, "video", uid)
            enrollment = request.form.get("enrollment", "")
            enrollment_scope = [uid, row["revision"], alias["revision"] if alias else None,
                                embed, form["revision"] if form else None]
            if group_scope is not None:
                enrollment_scope.append(group_scope)
            if enrollment:
                try:
                    pending = registration_serializer.loads(enrollment, max_age=1200)
                except BadSignature:
                    abort(403, "Open the registration form again.")
                if not form or pending != enrollment_scope:
                    abort(403, "Open the registration form again.")
            locked = mode == "password" and group_scope is None and not (
                enrollment or (request.method == "POST"
                               and try_password(con, operator, uid, request.form.get("password", ""), row["password_hash"]))
            )
            admitted = False
            sign_on = form_error = None
            if enrollment:
                admitted, sign_on, form_error = library_registration.admit(con, "video", uid, form, enrollment_scope)
            prompt = not locked and form is not None and not admitted
            timing = form["timing"] if form else "before"
            needs_registration = prompt and timing == "before"
            can_watch = not locked and not needs_registration
            surface = "embed" if embed else "watch"
            details = details_for(con, work) if can_watch else None
            panorama = details["panorama"] if details else "flat"
            projection_notice = None
            if panorama == "source":
                source_apmp = work.get("source_apmp")
                if isinstance(source_apmp, str) and source_apmp in projected_media.PREVIEWS:
                    panorama = source_apmp
                elif isinstance(source_apmp, str) and source_apmp in projected_media.FALLBACKS:
                    panorama, projection_notice = "flat", projected_media.FALLBACKS[source_apmp]
                else:
                    panorama = "360-mono" if work.get("source_projection") == "equirectangular" else "flat"
            appearance = library_appearance.resolve_settings(con, work, surface) if can_watch else None
            if panorama != "flat" and appearance is None:
                appearance = library_appearance.surface_defaults(surface)
            options = library_embed.options(request.args if embed else {}, appearance)
            if can_watch and not embed:
                autoplay = preferences.get("autoplay")
                if autoplay is not None:
                    options["autoplay"] = autoplay
                    if autoplay is True:
                        options["muted"] = True
                if preferences.get("muted") is not None:
                    options["muted"] = preferences["muted"]
            context = library_analytics.request_context(analytics_proxies) if (
                can_watch and not options["dnt"] and library_analytics.permitted()
            ) else None
            grant = {"group": group_scope} if group_scope is not None else {}
            if private_mode:
                grant["private_mode"] = mode_state["revision"]
            salesforce = app.extensions.get("salesforce_form_consent")
            salesforce_report = None
            if salesforce and context and admitted and not request.form.get("registration_action"):
                salesforce_report = salesforce.engagement_capture(con, work, form, enrollment_scope, request.form.get("email"), request.form.get("salesforce_form_consent", ""), request.form.get("salesforce_video_engagement_consent", ""))
                if salesforce_report:
                    grant["salesforce_engagement"] = salesforce_report
            if form and can_watch:
                grant["registration"] = form["revision"]
            if context and settings["download"]:
                grant["download"] = [surface, *context]
            payload = [uid, row["revision"], video["sha256"]]
            if alias is not None:
                payload.append(alias["revision"])
            if grant:
                payload.append(grant)
            token = serializer.dumps(payload) if can_watch else None
            switch_grant = None
            if embed and options["api"] and can_watch:
                publisher = library_analytics.source_origin(request.referrer)
                if switch_eligible(con, work, publisher):
                    switch_grant = embed_switch.dumps([uid, row["revision"], video["sha256"], publisher])
            protected_config = protected_cookie = None
            if protection_row is not None and token is not None:
                protected_cookie = protection.viewer_cookie()
                protected_config = protection.config(protection_row, video["sha256"], token, protected_cookie)
                if protected_config is None:
                    return private(render_template("video_protected_unavailable.html", title=title_for(con, work)), 503)
                panorama, projection_notice = "flat", None
            remote_eligible = bool(
                token and not private_mode and mode == "public" and settings["embed"] == "anywhere"
                and protection_row is None and form is None and group_scope is None and alias_slug is None
                and (appearance is None or appearance["remote_playback"])
                and not con.execute("""SELECT 1 FROM library_regional_availability
                    WHERE work=? AND json_extract(policy, '$.mode') != 'anywhere'""", (uid,)).fetchone()
            )
            airplay = remote_eligible and (appearance is None or appearance["airplay"])
            cast = remote_eligible and (appearance is None or appearance["chromecast"])
            remote_playback = airplay or cast
            # Browser receivers may load the media URL. Keep analytics download
            # context and all scoped grants out of the castable media URL.
            playback_token = serializer.dumps(payload[:3]) if remote_playback and grant else token
            hdr = hdr_playback(work) if token and protection_row is None else None
            hdr_token = hdr_serializer.dumps([token, surface, hdr["sha256"]]) if hdr else None
            dolby = dolby_playback(work) if token and protection_row is None else None
            dolby_token = hdr_serializer.dumps([token, surface, dolby["sha256"]]) if dolby else None
            engagement = appearance is None or not appearance["hide_engagement"]
            questions = question_session(con, work, token, surface) if token and engagement else None
            title = "Protected video" if locked else title_for(con, work)
            creator = creator_for_work(con, uid) if can_watch and mode == "public" and (
                not embed or (appearance and (appearance["profile_picture"] or appearance["byline"]))
            ) else None
            viewer_share = bool(token and mode == "public" and not group_scope and alias_slug is None
                                and (not embed or settings["embed"] == "anywhere"))
            upload_date = str(work.get("source_created_time") or work.get("library_added_at") or "")[:10]
            views = None
            if viewer_share and not embed and appearance and appearance["views"]:
                views = con.execute("SELECT coalesce(sum(played),0) FROM video_analytics_session WHERE work=?",
                                    (uid,)).fetchone()[0]
            logo = library_appearance.brand_image(con, appearance["logo"], root=root, work=work, surface=surface) if appearance else None
            title_font = library_appearance.brand_font(con, appearance.get("custom_font")) if appearance else None
            chapters = library_interactivity.readable_chapters(work) if can_watch and (
                appearance is None or (appearance["chapters"] and appearance["allow_seek"])
            ) else []
            rating_preferences = preferences or content_rating.PREFERENCE_DEFAULT
            viewer_row = (
                current_viewer(con, required=False) if can_watch and not embed else None
            )
            recommendation_viewer = viewer_row if engagement else None
            def recommendation_candidate(item, access):
                candidate_id = item["id"]
                handoff = library_peer_handoff.get(con, candidate_id)
                return (
                    not (access is not None and access["visibility"] != "public")
                    and playback(item) is not None
                    and not blocked(con, candidate_id)
                    and not protected_route(con, candidate_id)
                    and not protected_media.managed(con, candidate_id)
                    and not creator_private_mode.restricted(con, candidate_id)
                    and not (handoff and handoff["state"] == "pending")
                    and library_registration.active(con, "video", candidate_id) is None
                    and can_view_region(con, candidate_id, regional_proxies)
                    and not (
                        recommendation_viewer
                        and creator_blocks.video_blocked(
                            con, recommendation_viewer["id"], "work", candidate_id
                        )
                    )
                    and not content_rating.filtered(
                        rating_preferences, details_for(con, item)
                    )
                )
            presentation = library_interactivity.for_viewer(
                con, work, lambda: library_interactivity.public_videos(
                    con, read_works, title_for, permits, uid,
                    eligible_candidate=recommendation_candidate,
                ), embed=embed
            ) if can_watch and engagement else None
            poster_digest = selected_thumbnail(con, work) if can_watch else None
            poster = bool(presentation and presentation["ending"]["mode"] == "thumbnail"
                          and poster_digest)
            if presentation and presentation["ending"]["mode"] == "loop":
                options["loop"] = True
            if presentation and presentation["ending"]["mode"] == "share" and (
                not engagement or not viewer_share or (appearance and not appearance["share"])
            ):
                presentation = presentation | {"ending": {"mode": "default"}}
            rating = library_ratings.available(con, work) if can_watch and engagement else None
            if rating:
                rating["session"] = rating_serializer.dumps(
                    [token, video_version_key(work), rating["mode"], secrets.token_urlsafe(18)]
                )
            hubspot_origin = None
            if context and surface == "embed" and hubspot_origins:
                if media_events.eligible(con, work, context[0], hubspot_origins, hubspot, permits):
                    hubspot_origin = context[0]
            analytics = None
            if context:
                analytics = analytics_serializer.dumps(
                    [token, video_version_key(work), surface, secrets.token_urlsafe(18), context, original_language(work)]
                )
            start = (request.form.get("resume_at", "") if enrollment and timing == "during"
                     else request.args.get("start", ""))
            start = float(start) if re.fullmatch(r"[0-9]{1,6}(?:\.[0-9]{1,3})?", start) else 0
            duration = work.get("duration_seconds")
            if duration and start >= duration:
                start = 0
            form_token = registration_serializer.dumps(enrollment_scope) if prompt else None
            registration_view = library_registration.presentation(con, form, sign_on, mailchimp_target=("video", uid, enrollment_scope)) if form_token else None
            if registration_view and salesforce and not options["dnt"] and library_analytics.permitted():
                registration_view["salesforce_video_engagement_consent"] = salesforce.engagement_offer(con, work, form, enrollment_scope)
            indexable = (can_watch and mode == "public" and not embed and alias_slug is None and group_slug is None
                         and unrestricted_for_search(con, uid))
            canonical_origin = network_runtime.public_origin(team_origin)
            search_metadata = None
            if indexable and canonical_origin.startswith("https://"):
                image = selected_thumbnail(con, work)
                search_metadata = public_search_metadata.metadata(
                    canonical_origin, url_for("watch", kind="work", slug=uid), title,
                    details.get("description", "") if not appearance or appearance["description"] else "",
                    image=url_for("discovery_cover", kind="work", slug=uid, digest=image) if image else None,
                    upload_date=upload_date,
                    embed=url_for("embed_watch", kind="work", slug=uid) if settings["embed"] == "anywhere" else None,
                )
        high_sdr_source = (
            library_sdr_quality.source_for(root, work, video)
            if token and protection_row is None and not hdr and (appearance is None or appearance["quality"])
            else None
        )
        high_sdr_token = high_sdr_height = None
        if high_sdr_source:
            source, high_sdr_height = high_sdr_source
            high_sdr_token = sdr_serializer.dumps([playback_token, surface, source.name])
        oembed_origin = canonical_origin if (team_origin != "Unknown" or canonical_origin.startswith("https://")) else "Unknown"
        oembed_discovery = (
            library_embed.oembed_url(oembed_origin, uid)
            if not embed and mode == "public" and settings["embed"] == "anywhere"
            and form is None and alias_slug is None and group_scope is None
            else None
        )
        response = make_response(
            render_template("library_watch.html", work=uid, title=title, oembed_discovery=oembed_discovery, embed=embed,
                            public_origin=canonical_origin, viewer_signed_in=bool(viewer_row),
                            sdk_id=work.get("source_id") if work.get("provider") == "vimeo" and str(work.get("source_id", "")).isdigit() else uid,
                            search_metadata=search_metadata,
                            save_kind="work" if can_watch and mode == "public" and not embed else None, save_slug=uid,
                            report_work=uid if can_watch and mode == "public" and not embed and engagement else None,
                            allow_follow=engagement and not group_scope and alias_slug is None,
                            allow_public_comments=details.get("allow_public_comments", True) if details else True,
                            allow_viewer_collections=details.get("allow_viewer_collections", True) if details else False,
                            switch_grant=switch_grant,
                            creator=creator,
                            token=token, playback_token=playback_token, remote_playback=remote_playback,
                            airplay=airplay, cast=cast, hdr_token=hdr_token, high_sdr_token=high_sdr_token,
                            high_sdr_height=high_sdr_height, dolby_token=dolby_token,
                            tracks=viewer_tracks(work),
                            download=settings["download"] and not protected_config and engagement
                            and (appearance is None or appearance["show_download"]),
                            engagement=engagement, viewer_share=viewer_share, upload_date=upload_date, views=views,
                            viewer_embed=viewer_share and settings["embed"] == "anywhere",
                            audio_tracks=library_audio.tracks_for(work) if can_watch and not protected_config else [],
                            protected_config=protected_config,
                            stock_credits=stock_assets.public_credits(work) if can_watch else [],
                            audio_labels=library_audio.KINDS,
                            wrong_password=locked and request.method == "POST",
                            unlock_token=unlock_token, details=None if embed else details, start=start,
                            content_labels=content_rating.viewer_labels(details) if details else [],
                            descriptor_labels=content_rating.DESCRIPTORS,
                            panorama=panorama if panorama != "flat" else None,
                            projection_notice=projection_notice,
                            options=options, appearance=appearance, logo=logo, title_font=title_font, chapters=chapters,
                            presentation=presentation, poster=poster, rating=rating, analytics=analytics, hubspot_origin=hubspot_origin, questions=questions,
                            poster_url=url_for("media_poster", uid=uid) if poster_digest else None,
                            duration_seconds=duration if can_watch else None,
                            duration_label=format_duration(duration) if can_watch else None,
                            transcode_status=work.get("transcode_status") if can_watch else None,
                            share=share_paths(uid, row, private_mode)["watch"], registration=registration_view,
                            salesforce_report=bool(salesforce_report),
                            timed_registration=timing if prompt and timing != "before" else None,
                            registration_time=form["time_seconds"] if prompt else 0,
                            show_timed_registration=bool(enrollment),
                            enrollment=form_token, registration_error=form_error,
                            **viewer_locale.player_context(preferences),
                            **(viewer_locale.template_context(preferences) if not embed else {})),
            401 if locked and request.method == "POST" else 422 if form_error else 200,
        )
        response.headers["Content-Security-Policy"] = f"frame-ancestors {ancestors}"
        if not indexable:
            response.headers["X-Robots-Tag"] = "noindex, nofollow"
        if (analytics or form or questions or not embed or mode != "public"
                or group_scope is not None or alias_slug is not None
                or (presentation
                    and presentation.get("ending", {}).get("mode") == "more")):
            response.cache_control.private = True
            response.cache_control.no_store = True
        response.vary.add("Accept-Language")
        if protected_config:
            protection.set_cookie(response, protected_cookie)
        return response

    @app.route("/groups/<group_slug>/watch/<uid>", methods=("GET", "POST"))
    def protected_group_watch(group_slug, uid):
        return watch(uid, False, False, group_slug=group_slug)

    @app.route("/v/<slug>", methods=["GET", "POST"])
    def custom_watch(slug):
        return watch(None, False, False, alias_slug=slug)

    def authorized_playback(con, token):
        try:
            uid, revision, digest, *alias = serializer.loads(token, max_age=4 * 3600)
        except (BadSignature, ValueError):
            abort(404)
        if not can_view_region(con, uid, regional_proxies):
            abort(404)
        row = get_privacy(con, uid)
        if not row or row["revision"] != revision or blocked(con, uid):
            abort(404)
        extra = alias.pop() if alias and isinstance(alias[-1], dict) else {}
        mode_state = creator_private_mode.work_state(con, uid)
        mode_revision = mode_state["revision"] if mode_state and mode_state["enabled"] else None
        if extra.get("private_mode") != mode_revision:
            abort(404)
        if "group" in extra:
            scope = extra["group"]
            account = current_viewer(con, required=False)
            if group_protected.scope(con, scope[0], uid, account["id"] if account else None) != scope:
                abort(404)
        if alias and not library_share.current(con, uid, alias[0]):
            abort(404)
        form = library_registration.active(con, "video", uid)
        if form and extra.get("registration") != form["revision"]:
            abort(404)
        work = find_work(uid)
        video = playback(work) if work else None
        settings = decode_settings(row["settings"])
        if settings is None or video is None or video["sha256"] != digest or not permits(work, settings):
            abort(404)
        if "group" in extra and not group_asset_eligible(con, work, row):
            abort(404)
        return work, video, settings, extra

    def watch_grant(con, uid, token, _review, _secure):
        work, video, _, _ = authorized_playback(con, token)
        if work["id"] != uid:
            abort(404)
        return video["sha256"], None

    protection.register_delivery(app, "watch", watch_grant)
    app.extensions["stop_protected_playback"] = protection.start(app)

    question_session = library_video_questions.register(
        app, tx, root, viewer_key, team_origin, questions_enabled, lambda con, token: authorized_playback(con, token)[0],
    )

    @app.get("/shared-video/<token>")
    @app.get("/shared-video/<token>/caption/<int:track>")
    def shared_video(token, track=None, poster=False, artwork=None):
        with tx() as con:
            work, video, settings, grant = authorized_playback(con, token)
            if not poster and artwork is None and track is None and protected_media.managed(con, work["id"]):
                abort(404)
            download = request.args.get("download") == "1"
            if download and (poster or artwork or track is not None or not settings["download"]):
                abort(403)
            image = library_interactivity.artwork(con, work, artwork) if artwork else None
            if artwork and image is None:
                abort(404)
            if poster:
                thumbnail = selected_thumbnail(con, work)
                if not thumbnail:
                    abort(404)
        if image:
            response = send_file(BytesIO(image["content"]), mimetype=image["mime"])
            response.cache_control.no_store = True
            response.headers["X-Content-Type-Options"] = "nosniff"
            return response
        if poster:
            path = root / "objects" / thumbnail
            if not path.is_file():
                abort(404)
            kind = thumbnail_type(path)
            if not kind:
                abort(415)
            response = send_file(path, mimetype=kind)
            response.cache_control.no_store = True
            response.headers["X-Content-Type-Options"] = "nosniff"
            return response
        if track is not None:
            tracks = tracks_for(work)
            if not 0 <= track < len(tracks):
                abort(404)
            item, media_type = tracks[track], "text/vtt"
            expected = request.args.get("track_key")
            if expected is not None and expected != track_key(item):
                abort(404)
        else:
            item, media_type = video, "video/mp4"
        path = root / "objects" / item["sha256"]
        if not path.is_file():
            abort(404)
        if track is not None and request.args.get("transcript") == "1":
            if track_kind(item) not in ("captions", "subtitles"):
                abort(404)
            try:
                cues = subtitles.parse(path.read_bytes(), "vtt")
            except OSError:
                abort(404)
            except ValueError:
                abort(422, "The transcript could not be read.")
            return private(make_response({"cues": cues}))
        response = send_file(path, mimetype=media_type, conditional=True,
                             as_attachment=download, download_name="video.mp4" if download else None)
        if download and (origin := grant.get("download")):
            library_analytics.record_download(tx, work["id"], response, origin)
        if "group" in grant:
            response.cache_control.private = True
            response.cache_control.no_store = True
        return media_bandwidth.measure(response, tx, work["id"]) if track is None else response

    @app.get("/shared-hdr/<token>")
    def shared_hdr(token):
        try:
            view_token, surface, digest = hdr_serializer.loads(token, max_age=4 * 3600)
        except (BadSignature, ValueError):
            abort(404)
        with tx() as con:
            work, _, _, _ = authorized_playback(con, view_token)
            asset = next((item for item in (hdr_playback(work), dolby_playback(work))
                          if item and item["sha256"] == digest), None)
            if asset is None or not quality_allowed(con, work, surface):
                abort(404)
            if request.args.get("download") == "1":
                abort(403)
            path = root / "objects" / digest
            if not path.is_file():
                abort(404)
        if request.method == "HEAD" and request.args.get("availability") == "1":
            return private("", 204)
        response = private(send_file(path, mimetype=f"video/{asset['format']}", conditional=True))
        response.headers["X-Content-Type-Options"] = "nosniff"
        return media_bandwidth.measure(response, tx, work["id"])

    @app.get("/shared-video/<token>/poster")
    def shared_poster(token):
        return shared_video(token, poster=True)

    def quality_allowed(con, work, surface):
        appearance = library_appearance.resolve_settings(con, work, surface)
        return not protected_media.managed(con, work["id"]) and (appearance is None or appearance["quality"])

    @app.route("/shared-sdr/<token>", methods=["GET", "POST"])
    def shared_sdr(token):
        try:
            view_token, surface, digest = sdr_serializer.loads(token, max_age=4 * 3600)
        except (BadSignature, ValueError):
            abort(404)
        if request.args.get("download") == "1":
            abort(403)

        def authorized_source(con):
            work, standard, _, _ = authorized_playback(con, view_token)
            if not quality_allowed(con, work, surface):
                abort(404)
            source = library_sdr_quality.retained_source(root, work, standard)
            if source is None or source.name != digest:
                abort(404)
            return work, source

        if request.method == "POST":
            request.max_content_length = 256
            json_mutation(secure_site(team_origin, required=False) or request.is_secure, "X-CuePorch-Quality")
            with tx() as con:
                _, source = authorized_source(con)
            if not library_sdr_quality.prepare(root, source):
                return private("Higher resolution is unavailable right now.", 503)
            with tx() as con:
                authorized_source(con)
            return private("", 204)
        with tx() as con:
            work, source = authorized_source(con)
            path = library_sdr_quality.cache_path(root, source)
        if request.method == "HEAD" and request.args.get("availability") == "1":
            return private("", 204)
        try:
            response = private(send_file(path, mimetype="video/mp4", conditional=True))
        except FileNotFoundError:
            abort(404)
        response.headers["X-Content-Type-Options"] = "nosniff"
        return media_bandwidth.measure(response, tx, work["id"])

    @app.get('/shared-video/<token>/chapter-picture/<digest>')
    def shared_chapter_picture(token, digest):
        with tx() as con:
            work, video, settings, grant = authorized_playback(con, token)
            if not any(
                chapter.get('picture') == digest
                for chapter in library_interactivity.readable_chapters(work)
            ):
                abort(404)
        path = root / 'objects' / digest
        if not path.is_file():
            abort(404)
        kind = thumbnail_type(path)
        if not kind:
            abort(415)
        response = send_file(path, mimetype=kind)
        response.cache_control.no_store = True
        response.headers['X-Content-Type-Options'] = 'nosniff'
        return response

    @app.get("/shared-video/<token>/artwork/<digest>")
    def shared_artwork(token, digest):
        return shared_video(token, artwork=digest)

    @app.get("/shared-video/<token>/audio/<kind>/<language>/<digest>")
    def shared_audio(token, kind, language, digest):
        with tx() as con:
            work, _, settings, grant = authorized_playback(con, token)
            if protected_media.managed(con, work["id"]):
                abort(404)
            track = library_audio.get_track(library_audio.tracks_for(work), language, kind)
            if not track or digest != track["rendition"]["sha256"]:
                abort(404)
            download = request.args.get("download") == "1"
            if download and not settings["download"]:
                abort(403)
            path = root / "objects" / digest
            if not path.is_file():
                abort(404)
        response = send_file(path, mimetype="video/mp4", conditional=True, as_attachment=download,
                             download_name=f"video-{language}-{kind}.mp4" if download else None)
        if download and (origin := grant.get("download")):
            library_analytics.record_download(tx, work["id"], response, origin)
        if "group" in grant:
            response.cache_control.private = True
            response.cache_control.no_store = True
        return media_bandwidth.measure(response, tx, work["id"])

    @app.post("/viewer-rating/<session>")
    def viewer_rating(session):
        try:
            token, version, mode, nonce = rating_serializer.loads(session, max_age=4 * 3600)
        except (BadSignature, ValueError):
            abort(404)
        body = request.get_json()
        if not isinstance(body, dict):
            abort(400, "Choose a rating.")
        with tx() as con:
            work, _, _, _ = authorized_playback(con, token)
            if video_version_key(work) != version:
                abort(404)
            return library_ratings.rate(con, work, nonce, mode, body.get("score"))

    @app.route("/viewer-analytics/<session>/hubspot", methods=["PUT", "POST", "DELETE"])
    def viewer_hubspot_analytics(session):
        if not hubspot_origins:
            abort(404)
        try:
            token, version, surface, nonce, *context = analytics_serializer.loads(session, max_age=14400)
        except (BadSignature, ValueError):
            abort(404)
        if not context:
            abort(404)
        if surface != "embed":
            abort(404)
        source = context[0][0]
        if source not in hubspot_origins:
            abort(404)
        request.max_content_length = 65536
        body = json_mutation(secure_site(team_origin), "X-CuePorch-HubSpot-View")
        with tx() as con:
            if request.method == "DELETE" or not library_analytics.permitted():
                media_events.withdraw(con, nonce)
                return "", 403 if request.method == "PUT" else 204
            work, _, _, _ = authorized_playback(con, token)
            if video_version_key(work) != version:
                abort(404)
            catalog = media_events.eligible(con, work, source, hubspot_origins, hubspot, permits)
            if not catalog:
                abort(404)
            if request.method == "PUT":
                media_events.enable(con, hubspot, nonce, work, version, catalog, source, body, time.time())
            elif request.method == "POST":
                duration_ms = round((work.get("duration_seconds") or 0) * 1000)
                seq, intervals, played = media_events.sample_fields(body, duration_ms)
                media_events.observe(con, nonce, seq, intervals, duration_ms, played, time.time(), action)
            return "", 204

    @app.delete("/viewer-analytics/<session>/salesforce")
    def viewer_salesforce_withdraw(session):
        json_mutation(secure_site(team_origin),"X-CuePorch-Salesforce-View")
        try:
            token,version,*_ = analytics_serializer.loads(session,max_age=4*3600)
        except (BadSignature, ValueError):
            abort(404)
        with tx() as con:
            work,_,_,grant = authorized_playback(con,token)
            report = grant.get("salesforce_engagement")
            if not report or video_version_key(work) != version:
                abort(404)
            video_reports.revoke(con,report=report)
        return "",204


    @app.post("/viewer-analytics/<session>")
    def viewer_analytics(session):
        try:
            token, version, surface, nonce, *context = analytics_serializer.loads(session, max_age=4 * 3600)
        except (BadSignature, ValueError):
            abort(404)
        request.max_content_length = 128 * 1024
        with tx() as con:
            work, _, _, grant = authorized_playback(con, token)
            if video_version_key(work) != version:
                abort(404)
            if library_analytics.permitted():
                library_analytics.record(con, work, nonce, surface, request.get_json(),
                                         context[0] if context else None, viewer_key=viewer_key,
                                         source_language=context[1] if len(context) > 1 else None)
                if report := grant.get("salesforce_engagement"):
                    video_reports.link_sample(con, report, work["id"], version, nonce)
            elif report := grant.get("salesforce_engagement"):
                video_reports.revoke(con, report=report)
        return "", 204

    return watch
