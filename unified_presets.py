"""Unified lifecycle for workspace presets across every preset family."""

import json
import math
import time
import uuid
from contextlib import contextmanager

from flask import abort, render_template, request
from werkzeug.exceptions import HTTPException
from werkzeug.security import generate_password_hash

from browser_account_security import json_mutation, private, same_origin, secure_site
import library_appearance
import library_details
import library_folder_privacy
import library_privacy
import library_registration
import library_upload_metadata
import review_feedback
import review_settings
import safe_json
import workspace_preset_import
from library_trash import hidden


KINDS = ("embed", "watch", "theme", "registration", "review", "upload")
ASSET_KINDS = {
    "embed": workspace_preset_import.APPEARANCE,
    "watch": workspace_preset_import.APPEARANCE,
    "theme": workspace_preset_import.APPEARANCE,
    "registration": workspace_preset_import.REGISTRATION,
    "review": workspace_preset_import.REVIEW,
    "upload": workspace_preset_import.UPLOAD,
}
SECRET_KEYS = {"password", "password_hash"}
_ASCII_LOWER = str.maketrans("ABCDEFGHIJKLMNOPQRSTUVWXYZ", "abcdefghijklmnopqrstuvwxyz")
LEGACY_BACKFILL_LIMIT = 2000
LEGACY_BACKFILL_OWNERS = 100
LEGACY_CLEANUP_BATCH = 500
LEGACY_TRIM_CHARS = (
    " \t\n\r\x0b\x0c\x1c\x1d\x1e\x1f\x85\xa0\u1680"
    "\u2000\u2001\u2002\u2003\u2004\u2005\u2006\u2007\u2008\u2009\u200a"
    "\u2028\u2029\u202f\u205f\u3000"
)


def _password_value(body):
    if "password" not in body:
        return None
    value = body["password"]
    if not isinstance(value, str) or len(value) > 256:
        abort(400, "Enter a password of up to 256 characters.")
    return value if value.strip() else None


def _check_protected_password(body, password, protected):
    if "password" in body and password is None and protected:
        abort(400, "Enter a new password for this protected preset.")


def _appearance_legacy_key(surface, name):
    return f"appearance:{surface}:{name}"


def _registration_legacy_key(name):
    return f"registration:{name}"


def _ascii_fold(value):
    return value.translate(_ASCII_LOWER)


def _legacy_keys_match(existing_key, legacy_key, existing_name, name):
    if not isinstance(existing_key, str) or not isinstance(legacy_key, str):
        return False
    if _ascii_fold(existing_key) == _ascii_fold(legacy_key):
        return True
    return existing_name == name and existing_key.casefold() == legacy_key.casefold()


def _workspace_owner(con, actor):
    if not isinstance(actor, str) or not actor:
        return False
    if actor.startswith("event-api:"):
        return False
    if not actor.startswith("team:"):
        return True
    member = con.execute(
        "SELECT role FROM team_member WHERE id=? AND removed IS NULL", (actor[5:],)
    ).fetchone()
    return member is not None and member["role"] == "owner"


def _set_apply_password_hash(con, preset_id, password_hash):
    changed = con.execute(
        """SELECT 1 FROM workspace_preset_apply
           WHERE preset_id=? AND password_hash IS NOT ? LIMIT 1""",
        (preset_id, password_hash),
    ).fetchone()
    if changed is None:
        return
    con.execute(
        "UPDATE workspace_preset_apply SET password_hash=? WHERE preset_id=?",
        (password_hash, preset_id),
    )


SCHEMA = """
CREATE TABLE IF NOT EXISTS workspace_preset(
 id TEXT PRIMARY KEY,
 kind TEXT NOT NULL CHECK(kind IN ('embed','watch','theme','registration','review','upload')),
 name TEXT NOT NULL COLLATE NOCASE,
 settings TEXT NOT NULL,
 revision TEXT NOT NULL,
 legacy_key TEXT,
 requires_password INTEGER NOT NULL DEFAULT 0,
 created REAL NOT NULL,
 updated REAL NOT NULL);
CREATE UNIQUE INDEX IF NOT EXISTS workspace_preset_kind_name ON workspace_preset(kind,name);
CREATE UNIQUE INDEX IF NOT EXISTS workspace_preset_kind_legacy
 ON workspace_preset(kind,legacy_key) WHERE legacy_key IS NOT NULL;
CREATE TABLE IF NOT EXISTS workspace_preset_default(
 kind TEXT PRIMARY KEY CHECK(kind IN ('embed','watch','theme','registration','review','upload')),
 preset_id TEXT NOT NULL REFERENCES workspace_preset(id) ON DELETE CASCADE,
 password_hash TEXT,
 updated REAL NOT NULL,
 workspace_scope INTEGER NOT NULL DEFAULT 1);
CREATE TABLE IF NOT EXISTS workspace_preset_apply(
 kind TEXT NOT NULL,
 scope TEXT NOT NULL CHECK(scope IN ('work','folder')),
 target TEXT NOT NULL,
 preset_id TEXT NOT NULL REFERENCES workspace_preset(id) ON DELETE CASCADE,
 password_hash TEXT,
 updated REAL NOT NULL,
 PRIMARY KEY(kind,scope,target));
CREATE INDEX IF NOT EXISTS workspace_preset_apply_preset ON workspace_preset_apply(preset_id);
"""


def _check_name(value):
    if not isinstance(value, str):
        abort(400, "Enter a preset name of up to 80 characters.")
    name = value.strip()
    if not 1 <= len(name) <= 80 or any(ord(char) < 32 for char in name):
        abort(400, "Enter a preset name of up to 80 characters.")
    return name


def _revision():
    return uuid.uuid4().hex


def _encoded(settings):
    return json.dumps(settings, sort_keys=True)


def _decode_legacy_json(raw):
    return safe_json.loads(raw)


def _settings(row):
    value = safe_json.loads(row["settings"], {})
    return value if isinstance(value, dict) else {}


def _scrub(value):
    return safe_json.scrub(value, SECRET_KEYS)


def _scrub_input(value, message="Choose valid preset settings."):
    if not safe_json.within_depth(value):
        abort(400, message)
    return _scrub(value)


def _review_settings(con, settings):
    if not isinstance(settings, dict):
        abort(400, "Choose valid review settings.")
    updated = {key: settings.get(key, default) for key, default in review_settings.DEFAULTS.items()}
    if any(type(updated[key]) is not bool for key, default in review_settings.DEFAULTS.items()
           if isinstance(default, bool)):
        abort(400, "Use a valid review setting.")
    lifetime = updated["lifetime_seconds"]
    if (type(lifetime) not in (int, float) or not 0 < lifetime < 253402300799 - time.time()
            or not math.isfinite(lifetime)):
        abort(400, "Choose a future expiration date.")
    logo = updated["logo"]
    if logo is not None and (not isinstance(logo, str) or not con.execute(
            "SELECT 1 FROM review_logo WHERE digest=?", (logo,)).fetchone()):
        abort(400, "Choose an uploaded review logo.")
    return updated


def _upload_settings(con, settings):
    if not isinstance(settings, dict):
        abort(400, "Choose valid upload default settings.")
    has_metadata = library_upload_metadata.FIELD in settings
    metadata = settings.get(library_upload_metadata.FIELD, {})
    if not isinstance(metadata, dict):
        abort(400, "Choose valid upload metadata defaults.")
    metadata = library_upload_metadata.validate(metadata, con)
    values = library_privacy.DEFAULTS | {
        key: settings.get(key, default) for key, default in library_privacy.DEFAULTS.items()
    }
    probe = dict(values)
    if values.get("visibility") == "password":
        probe["password"] = settings.get("password") or "preset-validation"
    normalized, _ = library_privacy.requested_settings(probe)
    result = dict(normalized)
    if has_metadata:
        result[library_upload_metadata.FIELD] = metadata
    return result


def _legacy_upload_metadata(metadata):
    if not isinstance(metadata, dict):
        return None
    result = {}
    for key, value in metadata.items():
        if key not in library_upload_metadata.FIELDS:
            continue
        try:
            validated = library_upload_metadata.validate({key: value})
        except (HTTPException, TypeError, ValueError):
            continue
        if key in validated:
            result[key] = validated[key]
    return result


def _legacy_upload_settings(raw):
    if not isinstance(raw, dict):
        raw = {}
    visibility = raw.get("visibility")
    if not isinstance(visibility, str) or visibility not in library_privacy.MODES:
        privacy = library_privacy.DEFAULTS.copy()
    else:
        embed = raw.get("embed")
        if embed not in ("disabled", "anywhere", "domains"):
            embed = "disabled"
        raw_domains = raw.get("domains")
        domains = []
        if embed == "domains" and isinstance(raw_domains, list) and len(raw_domains) <= 50:
            for entry in raw_domains:
                if not isinstance(entry, str):
                    continue
                try:
                    domains.append(library_privacy.normalize_domain(entry))
                except (ValueError, UnicodeError):
                    continue
        domains = sorted(set(domains))
        download = raw.get("download")
        if type(download) is not bool:
            download = False
        if visibility == "embed_only" and embed == "disabled":
            visibility, embed, domains = "private", "disabled", []
        elif embed == "domains" and not domains:
            embed = "disabled"
            if visibility == "embed_only":
                visibility = "private"
        privacy = (
            library_privacy.DEFAULTS.copy()
            if visibility == "private"
            else dict(visibility=visibility, embed=embed, domains=domains, download=download)
        )
    settings = dict(privacy)
    if library_upload_metadata.FIELD in raw:
        metadata = _legacy_upload_metadata(raw[library_upload_metadata.FIELD])
        if metadata is not None:
            settings[library_upload_metadata.FIELD] = metadata
    return settings


def _normalize(con, kind, settings):
    if kind in ("embed", "watch"):
        return library_appearance.validate(con, settings, kind)
    if kind == "theme":
        if not isinstance(settings, dict):
            abort(400, "Choose valid page theme settings.")
        values = library_appearance.validate(con, settings, "watch")
        page = {key: values[key] for key in library_appearance.PAGE_FIELDS if key in settings}
        if settings.get("custom_font") is not None:
            page["custom_font"] = values["custom_font"]
        if not page:
            abort(400, "Choose page theme settings.")
        return page
    if kind == "registration":
        if not isinstance(settings, dict):
            abort(400, "Choose valid registration settings.")
        if not isinstance(settings.get("appearance", {}), dict):
            abort(400, "Choose valid registration settings.")
        values = library_registration.validate_preset(settings)
        library_registration.check_images(con, values)
        return values
    if kind == "review":
        return _review_settings(con, settings)
    if kind == "upload":
        return _upload_settings(con, settings)
    abort(400, "Choose a supported preset kind.")


def _set_default_row(con, kind, preset_id, password_hash, workspace_scope=1):
    scope = 1 if workspace_scope else 0
    row = con.execute(
        "SELECT preset_id,password_hash,workspace_scope FROM workspace_preset_default WHERE kind=?",
        (kind,),
    ).fetchone()
    if (row and row["preset_id"] == preset_id and row["password_hash"] == password_hash
            and row["workspace_scope"] == scope):
        return
    con.execute(
        """INSERT INTO workspace_preset_default(kind,preset_id,password_hash,updated,workspace_scope)
           VALUES(?,?,?,?,?)
           ON CONFLICT(kind) DO UPDATE SET preset_id=excluded.preset_id,
           password_hash=excluded.password_hash,updated=excluded.updated,
           workspace_scope=excluded.workspace_scope""",
        (kind, preset_id, password_hash, time.time(), scope),
    )


def _clear_legacy_key(con, kind, legacy_key, except_id=None):
    duplicate = con.execute(
        """SELECT 1 FROM workspace_preset
           WHERE kind=? AND legacy_key=? AND id<>? LIMIT 1""",
        (kind, legacy_key, except_id or ""),
    ).fetchone()
    if duplicate is None:
        return
    con.execute(
        "UPDATE workspace_preset SET legacy_key=NULL WHERE kind=? AND legacy_key=? AND id<>?",
        (kind, legacy_key, except_id or ""),
    )


def _update_row(con, row, settings, *, name=None, legacy_key=..., requires=None):
    target_name = row["name"] if name is None else name
    target_legacy = row["legacy_key"] if legacy_key is ... else legacy_key
    target_requires = row["requires_password"] if requires is None else int(bool(requires))
    current = _settings(row)
    if (current == settings and row["name"] == target_name and row["legacy_key"] == target_legacy
            and row["requires_password"] == target_requires):
        return row["id"]
    con.execute(
        """UPDATE workspace_preset SET name=?,settings=?,revision=?,legacy_key=?,
           requires_password=?,updated=? WHERE id=?""",
        (target_name, _encoded(settings), _revision(), target_legacy, target_requires,
         time.time(), row["id"]),
    )
    return row["id"]


def _sync_legacy_record(con, kind, name, settings, legacy_key, requires):
    linked = con.execute(
        "SELECT * FROM workspace_preset WHERE kind=? AND legacy_key=?", (kind, legacy_key)
    ).fetchone()
    named = con.execute(
        "SELECT * FROM workspace_preset WHERE kind=? AND name=?", (kind, name)
    ).fetchone()
    target = linked or named
    if (linked is None and named is not None and named["legacy_key"]
            and not _legacy_keys_match(named["legacy_key"], legacy_key, named["name"], name)):
        return None
    if target is not None:
        _clear_legacy_key(con, kind, legacy_key, target["id"])
        return _update_row(con, target, settings, name=name, legacy_key=legacy_key,
                           requires=requires)
    if named is not None:
        return None
    uid = uuid.uuid4().hex
    now = time.time()
    con.execute(
        """INSERT INTO workspace_preset(id,kind,name,settings,revision,legacy_key,
           requires_password,created,updated) VALUES(?,?,?,?,?,?,?,?,?)""",
        (uid, kind, name, _encoded(settings), _revision(), legacy_key,
         int(bool(requires)), now, now),
    )
    return uid


def _legacy_present(kind, legacy_key, appearance, registrations):
    if kind in ("watch", "embed"):
        parts = legacy_key.split(":", 2)
        return len(parts) == 3 and parts[2] in appearance.get(parts[1], ())
    if kind == "registration":
        parts = legacy_key.split(":", 1)
        return len(parts) == 2 and parts[1] in registrations
    return True


def _remove_preset_row(con, uid):
    con.execute("DELETE FROM workspace_preset_apply WHERE preset_id=?", (uid,))
    con.execute("DELETE FROM workspace_preset_default WHERE preset_id=?", (uid,))
    con.execute("DELETE FROM workspace_preset WHERE id=?", (uid,))


def _cleanup_stale_shared_legacy(con):
    appearance = {}
    for row in con.execute("SELECT surface,name FROM video_appearance_preset").fetchall():
        if not isinstance(row["name"], str):
            continue
        appearance.setdefault(row["surface"], set()).add(row["name"].strip())
    registrations = {
        row["name"].strip() for row in con.execute("SELECT name FROM viewer_form_preset").fetchall()
        if isinstance(row["name"], str)
    }
    last_id = ""
    while True:
        batch = con.execute(
            """SELECT id,kind,legacy_key FROM workspace_preset
               WHERE kind IN ('embed','watch','registration') AND legacy_key IS NOT NULL
                 AND id>?
               ORDER BY id LIMIT ?""",
            (last_id, LEGACY_CLEANUP_BATCH),
        ).fetchall()
        if not batch:
            break
        for row in batch:
            if not _legacy_present(row["kind"], row["legacy_key"], appearance, registrations):
                _remove_preset_row(con, row["id"])
        last_id = batch[-1]["id"]


def _sync_appearance_legacy_row(con, row):
    try:
        surface = row["surface"]
        raw = _decode_legacy_json(row["settings"])
        if (surface not in library_appearance.SURFACES or not isinstance(raw, dict)
                or not isinstance(row["name"], str)):
            return False
        name = row["name"].strip()
        if not 1 <= len(name) <= 80:
            return False
        values = library_appearance.expanded_settings(surface, raw)
        return _sync_legacy_record(con, surface, name, values,
                                   _appearance_legacy_key(surface, name), 0) is not None
    except (TypeError, ValueError, AttributeError, RecursionError):
        return False


def _sync_registration_legacy_row(con, row):
    try:
        raw = _decode_legacy_json(row["settings"])
        if not isinstance(raw, dict) or not isinstance(row["name"], str):
            return False
        if not isinstance(raw.get("appearance", {}), dict):
            return False
        if "fields" in raw and not isinstance(raw["fields"], list):
            return False
        if "translations" in raw and not isinstance(raw["translations"], dict):
            return False
        name = row["name"].strip()
        if not 1 <= len(name) <= 80:
            return False
        configured = library_registration.configured(raw)
        appearance = configured["appearance"]
        if any(appearance.get(field) is not None and not isinstance(appearance.get(field), str)
               for field in ("logo", "background_image")):
            return False
        values = library_registration.validate_preset(configured)
        return _sync_legacy_record(con, "registration", name, values,
                                   _registration_legacy_key(name), 0) is not None
    except (TypeError, ValueError, AttributeError, LookupError, RecursionError, HTTPException):
        return False


def _sync_shared_legacy(con, limit=None):
    if limit is None:
        for row in con.execute(
                "SELECT surface,name,settings FROM video_appearance_preset ORDER BY surface,name").fetchall():
            _sync_appearance_legacy_row(con, row)
        for row in con.execute("SELECT name,settings FROM viewer_form_preset ORDER BY name").fetchall():
            _sync_registration_legacy_row(con, row)
    else:
        remaining, cursor = limit, None
        while remaining:
            cursor_sql, cursor_params = "", ()
            if cursor is not None:
                cursor_sql = " AND (v.surface>? OR (v.surface=? AND v.name>?))"
                cursor_params = (cursor[0], cursor[0], cursor[1])
            batch = con.execute(
                """SELECT v.surface,v.name,v.settings FROM video_appearance_preset v
                   WHERE v.surface IN ('watch','embed')
                     AND typeof(v.name)='text'
                     AND typeof(v.settings)='text'
                     AND CASE WHEN json_valid(v.settings) THEN json_type(v.settings) END='object'
                     AND length(trim(v.name,?)) BETWEEN 1 AND 80
                     AND NOT EXISTS (
                         SELECT 1 FROM workspace_preset w
                         WHERE w.kind=v.surface
                           AND (w.legacy_key COLLATE NOCASE =
                                ('appearance:' || v.surface || ':' || trim(v.name,?))
                                OR (w.name=trim(v.name,?) AND w.legacy_key IS NOT NULL))
                     )""" + cursor_sql + """
                   ORDER BY v.surface,v.name LIMIT ?""",
                (LEGACY_TRIM_CHARS, LEGACY_TRIM_CHARS, LEGACY_TRIM_CHARS,
                 *cursor_params, remaining),
            ).fetchall()
            if not batch:
                break
            for row in batch:
                if _sync_appearance_legacy_row(con, row):
                    remaining -= 1
                    if remaining == 0:
                        break
            cursor = (batch[-1]["surface"], batch[-1]["name"])

        remaining, cursor = limit, None
        while remaining:
            cursor_sql = " AND v.name>?" if cursor is not None else ""
            cursor_params = (cursor,) if cursor is not None else ()
            batch = con.execute(
                """SELECT v.name,v.settings FROM viewer_form_preset v
                   WHERE typeof(v.name)='text'
                     AND typeof(v.settings)='text'
                     AND CASE WHEN json_valid(v.settings) THEN json_type(v.settings) END='object'
                     AND COALESCE(CASE WHEN json_valid(v.settings)
                                       THEN json_type(v.settings,'$.appearance') END,'object')='object'
                     AND COALESCE(CASE WHEN json_valid(v.settings)
                                       THEN json_type(v.settings,'$.fields') END,'array')='array'
                     AND COALESCE(CASE WHEN json_valid(v.settings)
                                       THEN json_type(v.settings,'$.translations') END,'object')='object'
                     AND length(trim(v.name,?)) BETWEEN 1 AND 80
                     AND NOT EXISTS (
                         SELECT 1 FROM workspace_preset w
                         WHERE w.kind='registration'
                           AND (w.legacy_key COLLATE NOCASE = ('registration:' || trim(v.name,?))
                                OR (w.name=trim(v.name,?) AND w.legacy_key IS NOT NULL))
                     )""" + cursor_sql + """
                   ORDER BY v.name LIMIT ?""",
                (LEGACY_TRIM_CHARS, LEGACY_TRIM_CHARS, LEGACY_TRIM_CHARS,
                 *cursor_params, remaining),
            ).fetchall()
            if not batch:
                break
            for row in batch:
                if _sync_registration_legacy_row(con, row):
                    remaining -= 1
                    if remaining == 0:
                        break
            cursor = batch[-1]["name"]
    _cleanup_stale_shared_legacy(con)

    review = con.execute(
        "SELECT settings,password_hash FROM review_defaults WHERE id=1"
    ).fetchone()
    if review is not None:
        raw = _decode_legacy_json(review["settings"])
        settings = review_settings.normalize(raw)
        requires = bool(review["password_hash"])
        default = _default_preset(con, "review")
        linked = con.execute(
            "SELECT * FROM workspace_preset WHERE kind='review' AND legacy_key='review:default'"
        ).fetchone()
        target = default or linked
        if target is None:
            uid = _sync_legacy_record(con, "review", "Workspace review defaults", settings,
                                      "review:default", requires)
        else:
            _clear_legacy_key(con, "review", "review:default", target["id"])
            uid = _update_row(con, target, settings, legacy_key="review:default",
                              requires=requires)
        if uid is not None:
            _set_default_row(con, "review", uid, review["password_hash"])
            if (review["password_hash"] is None or default is None
                    or default["id"] != uid
                    or default["default_password_hash"] != review["password_hash"]):
                _set_apply_password_hash(con, uid, review["password_hash"])


def _sync_upload_legacy(con, actor):
    upload = con.execute(
        "SELECT settings,password_hash FROM library_upload_defaults WHERE actor=?", (actor,)
    ).fetchone()
    if upload is not None:
        raw = _decode_legacy_json(upload["settings"])
        settings = _legacy_upload_settings(raw)
        requires = bool(upload["password_hash"])
        key = f"upload:{actor}"
        linked = con.execute(
            "SELECT * FROM workspace_preset WHERE kind='upload' AND legacy_key=?", (key,)
        ).fetchone()
        default = con.execute(
            """SELECT p.*, d.workspace_scope AS default_workspace_scope
               FROM workspace_preset_default d JOIN workspace_preset p
               ON p.id=d.preset_id WHERE d.kind='upload'"""
        ).fetchone()
        target = linked
        if target is None and default is not None and default["legacy_key"] in (None, key):
            target = default
        uid = None
        if target is None:
            name = "Workspace upload defaults"
            if con.execute(
                    "SELECT 1 FROM workspace_preset WHERE kind='upload' AND name=?", (name,)
            ).fetchone() is not None:
                suffix = " (" + str(actor)[-12:] + ")"
                name = name[:80 - len(suffix)].rstrip() + suffix
            if con.execute(
                    "SELECT 1 FROM workspace_preset WHERE kind='upload' AND name=?", (name,)
            ).fetchone() is None:
                uid = _sync_legacy_record(con, "upload", name, settings, key, requires)
        else:
            _clear_legacy_key(con, "upload", key, target["id"])
            uid = _update_row(con, target, settings, legacy_key=key, requires=requires)
        if uid is not None and (default is None or default["id"] == uid):
            scope = 0 if default is None else default["default_workspace_scope"]
            _set_default_row(con, "upload", uid, upload["password_hash"], workspace_scope=scope)


def reconcile_withdrawn_upload_modes(con, removed):
    """Reset unified upload presets whose visibility mode was withdrawn."""
    if not removed:
        return
    for row in con.execute("SELECT * FROM workspace_preset WHERE kind='upload'").fetchall():
        raw = _decode_legacy_json(row["settings"])
        visibility = raw.get("visibility") if isinstance(raw, dict) else None
        if not isinstance(visibility, str) or visibility not in removed:
            continue
        settings = dict(raw)
        settings.update(library_privacy.DEFAULTS)
        settings.pop("password", None)
        settings.pop("password_hash", None)
        uid = _update_row(con, row, settings, requires=False)
        _set_apply_password_hash(con, uid, None)
        con.execute(
            """UPDATE workspace_preset_default SET password_hash=NULL,updated=?
               WHERE kind='upload' AND preset_id=? AND password_hash IS NOT NULL""",
            (time.time(), uid),
        )


@contextmanager
def _sync_transaction(con):
    if con.in_transaction:
        yield
        return
    con.execute("PRAGMA busy_timeout=30000")
    con.execute("BEGIN IMMEDIATE")
    try:
        yield
    except BaseException:
        con.rollback()
        raise
    else:
        con.commit()


def sync_from_legacy(con, actor):
    """Make legacy per-feature presets visible in the unified store without losing edits."""
    if not isinstance(actor, str) or not actor or not _workspace_owner(con, actor):
        return
    with _sync_transaction(con):
        _sync_shared_legacy(con)
        _sync_upload_legacy(con, actor)


def backfill_legacy(con):
    """Bounded startup promotion of pre-existing legacy presets into the unified store."""
    with _sync_transaction(con):
        _sync_shared_legacy(con, LEGACY_BACKFILL_LIMIT)
        actors = [
            row["actor"] for row in con.execute(
                """SELECT d.actor FROM library_upload_defaults d
                   WHERE (d.actor='operator' OR EXISTS (
                              SELECT 1 FROM team_member m
                              WHERE m.removed IS NULL AND m.role='owner'
                                AND d.actor='team:' || m.id))
                     AND NOT EXISTS (
                         SELECT 1 FROM workspace_preset w
                         WHERE w.kind='upload' AND w.legacy_key='upload:' || d.actor)
                   ORDER BY d.actor LIMIT ?""",
                (LEGACY_BACKFILL_OWNERS,),
            )
        ]
        for actor in actors:
            _sync_upload_legacy(con, actor)


def _placement_folder(con, uid):
    row = con.execute("SELECT folder FROM library_placement WHERE work=?", (uid,)).fetchone()
    return row["folder"] if row else None


def _ancestors(con, folder):
    result, seen = [], set()
    while folder and folder not in seen:
        row = con.execute(
            "SELECT id,parent FROM library_folder WHERE id=?", (folder,)
        ).fetchone()
        if row is None:
            break
        result.append(row["id"])
        seen.add(row["id"])
        folder = row["parent"]
    return result


def _assignment(con, kind, scope, target):
    return con.execute(
        """SELECT p.*, a.password_hash AS apply_password_hash
           FROM workspace_preset_apply a JOIN workspace_preset p ON p.id=a.preset_id
           WHERE a.kind=? AND a.scope=? AND a.target=?""",
        (kind, scope, target),
    ).fetchone()


def _default_preset(con, kind):
    return con.execute(
        """SELECT p.*, d.password_hash AS default_password_hash,
                  d.workspace_scope AS default_workspace_scope
           FROM workspace_preset_default d JOIN workspace_preset p ON p.id=d.preset_id
           WHERE d.kind=?""",
        (kind,),
    ).fetchone()


def _apply_theme(base, theme):
    values = dict(base)
    values.pop("custom_font", None)
    values.update({
        key: theme[key] for key in library_appearance.PAGE_FIELDS | {"custom_font"}
        if key in theme
    })
    return values


def _folder_assignment(con, uid, kind):
    for folder in _ancestors(con, _placement_folder(con, uid)):
        row = _assignment(con, kind, "folder", folder)
        if row is not None:
            return row
    return None


def _nearest_appearance_setting(con, uid, kind):
    for folder in _ancestors(con, _placement_folder(con, uid)):
        row = _assignment(con, kind, "folder", folder)
        if row is not None:
            return _settings(row)
    default = _default_preset(con, kind)
    return _settings(default) if default is not None else None


def _effective_theme(con, uid):
    work = _assignment(con, "theme", "work", uid)
    if work is not None:
        return _settings(work)
    return _nearest_appearance_setting(con, uid, "theme")


def appearance_for_work(con, uid, surface):
    if surface not in library_appearance.SURFACES:
        return None
    ancestors = _ancestors(con, _placement_folder(con, uid))
    if surface == "embed":
        for folder in ancestors:
            direct = _assignment(con, surface, "folder", folder)
            if direct is not None:
                return _settings(direct)
        default = _default_preset(con, surface)
        return _settings(default) if default is not None else None
    watch = _nearest_appearance_setting(con, uid, "watch")
    theme = _effective_theme(con, uid)
    if watch is None and theme is None:
        return None
    base = watch if watch is not None else library_appearance.surface_defaults("watch")
    return _apply_theme(base, theme) if theme is not None else base


def clear_work_appearance(con, uid, surface):
    if surface == "embed":
        con.execute(
            "DELETE FROM workspace_preset_apply WHERE kind='embed' AND scope='work' AND target=?",
            (uid,),
        )
    elif surface == "watch":
        con.execute(
            """DELETE FROM workspace_preset_apply WHERE kind IN ('watch','theme')
               AND scope='work' AND target=?""",
            (uid,),
        )


def registration_for_work(con, uid):
    row = _assignment(con, "registration", "work", uid)
    if row is None:
        row = _folder_assignment(con, uid, "registration")
    if row is None:
        row = _default_preset(con, "registration")
    if row is None:
        return None
    return _settings(row), row["revision"]


def _review_password_hash(con, row, stored_hash):
    if not row["requires_password"]:
        return None
    if stored_hash:
        return stored_hash
    if row["legacy_key"] != "review:default":
        return None
    legacy = con.execute(
        "SELECT password_hash FROM review_defaults WHERE id=1"
    ).fetchone()
    return legacy["password_hash"] if legacy is not None else None


def review_defaults_for_work(con, uid):
    row = _assignment(con, "review", "work", uid)
    if row is None:
        row = _folder_assignment(con, uid, "review")
    if row is not None:
        return _settings(row), _review_password_hash(con, row, row["apply_password_hash"])
    default = _default_preset(con, "review")
    if default is None:
        return None, None
    return _settings(default), _review_password_hash(
        con, default, default["default_password_hash"]
    )


def review_defaults_for_folder(con, folder):
    for ancestor in _ancestors(con, folder):
        row = _assignment(con, "review", "folder", ancestor)
        if row is None:
            continue
        return _settings(row), _review_password_hash(con, row, row["apply_password_hash"])
    default = _default_preset(con, "review")
    if default is None:
        return None, None
    return _settings(default), _review_password_hash(
        con, default, default["default_password_hash"]
    )


def _upload_default_for_actor(con, actor=None):
    row = _default_preset(con, "upload")
    if row is None:
        return None
    if (actor is not None and not row["default_workspace_scope"]
            and row["legacy_key"] != f"upload:{actor}"):
        return None
    return row


def upload_workspace_default(con, actor=None):
    row = _upload_default_for_actor(con, actor)
    return _settings(row) if row is not None else None


def upload_workspace_password_hash(con, actor=None):
    row = _upload_default_for_actor(con, actor)
    return row["default_password_hash"] if row is not None else None


def theme_settings(con, name):
    row = con.execute(
        "SELECT settings FROM workspace_preset WHERE kind='theme' AND name=?", (name,)
    ).fetchone()
    raw = _decode_legacy_json(row["settings"]) if row is not None else None
    return raw if isinstance(raw, dict) else None


def _default_id(con, kind):
    row = con.execute(
        "SELECT preset_id FROM workspace_preset_default WHERE kind=?", (kind,)
    ).fetchone()
    return row["preset_id"] if row is not None else None


def _serialize(con, row):
    return dict(
        id=row["id"],
        kind=row["kind"],
        name=row["name"],
        settings=_scrub(_settings(row)),
        revision=row["revision"],
        workspace_default=row["id"] == _default_id(con, row["kind"]),
        requires_new_password=bool(row["requires_password"]),
        created=row["created"],
        updated=row["updated"],
    )


def _preset_row(con, uid):
    row = con.execute("SELECT * FROM workspace_preset WHERE id=?", (uid,)).fetchone()
    if row is None:
        abort(404, "Choose a saved preset.")
    return row


def _check_revision(row, body):
    if "revision" in body and body["revision"] != row["revision"]:
        abort(409, "This preset changed. Reload it and try again.")


def _copy_name(con, kind, base):
    for number in range(1, 1000):
        suffix = " copy" if number == 1 else f" copy {number}"
        candidate = base[:80 - len(suffix)].rstrip() + suffix
        if con.execute(
                "SELECT 1 FROM workspace_preset WHERE kind=? AND name=?", (kind, candidate)
        ).fetchone() is None:
            return candidate
    abort(409, "Choose a distinct preset name.")


def _mirror_appearance(con, kind, name, settings, old_name=None):
    if old_name is not None and old_name != name:
        con.execute(
            "DELETE FROM video_appearance_preset WHERE surface=? AND name=?", (kind, old_name)
        )
    library_appearance.save_preset(con, kind, name, settings, replace=True)


def _mirror_registration(con, name, settings, old_name=None):
    if old_name is not None and old_name != name:
        con.execute("DELETE FROM viewer_form_preset WHERE name=?", (old_name,))
    library_registration.save_preset(con, name, settings, replace=True)


def _save_review_default(con, settings, password_supplied, password_value, clear_hash):
    if password_supplied and (
            not isinstance(password_value, str) or not password_value.strip()
            or len(password_value) > 256):
        abort(400, "Enter a password of up to 256 characters.")
    body = dict(settings)
    if password_supplied:
        body["password"] = password_value
    elif clear_hash:
        body["remove_password"] = True
    saved = review_settings.save_defaults(con, body)
    saved.pop("password", None)
    row = con.execute("SELECT password_hash FROM review_defaults WHERE id=1").fetchone()
    return saved, row["password_hash"] if row is not None else None


def _save_upload_default(con, actor, settings, body, enforce_sharing):
    payload = library_privacy.DEFAULTS | {
        key: settings.get(key, default) for key, default in library_privacy.DEFAULTS.items()
    }
    payload[library_upload_metadata.FIELD] = settings.get(library_upload_metadata.FIELD, {})
    password = _password_value(body)
    if password is not None:
        payload["password"] = password
    saved, password_hash, metadata = library_privacy.save_upload_defaults(
        con, actor, payload, enforce_sharing
    )
    canonical = dict(saved)
    if metadata or library_upload_metadata.FIELD in settings:
        canonical[library_upload_metadata.FIELD] = metadata
    return canonical, password_hash


def _update_metadata_refs(con, fields, name, replacement=None):
    target = _ascii_fold(name)

    def changed(metadata):
        result = dict(metadata)
        dirty = False
        for field in fields:
            value = result.get(field)
            if isinstance(value, str) and _ascii_fold(value) == target:
                if replacement is None:
                    result.pop(field)
                else:
                    result[field] = replacement
                dirty = True
        return result, dirty

    for row in con.execute("SELECT folder,settings FROM library_folder_upload_metadata").fetchall():
        raw = _decode_legacy_json(row["settings"])
        if not isinstance(raw, dict):
            continue
        updated, dirty = changed(raw)
        if not dirty:
            continue
        if updated:
            con.execute(
                "UPDATE library_folder_upload_metadata SET settings=? WHERE folder=?",
                (json.dumps(updated), row["folder"]),
            )
        else:
            con.execute("DELETE FROM library_folder_upload_metadata WHERE folder=?", (row["folder"],))
    for row in con.execute("SELECT id,settings FROM workspace_preset WHERE kind='upload'").fetchall():
        raw = _decode_legacy_json(row["settings"])
        if not isinstance(raw, dict):
            continue
        metadata = raw.get(library_upload_metadata.FIELD)
        if not isinstance(metadata, dict):
            continue
        updated, dirty = changed(metadata)
        if not dirty:
            continue
        raw[library_upload_metadata.FIELD] = updated
        con.execute(
            "UPDATE workspace_preset SET settings=?,revision=?,updated=? WHERE id=?",
            (_encoded(raw), _revision(), time.time(), row["id"]),
        )
    for row in con.execute("SELECT actor,settings FROM library_upload_defaults").fetchall():
        raw = _decode_legacy_json(row["settings"])
        if not isinstance(raw, dict):
            continue
        metadata = raw.get(library_upload_metadata.FIELD)
        if not isinstance(metadata, dict):
            continue
        updated, dirty = changed(metadata)
        if not dirty:
            continue
        if updated:
            raw[library_upload_metadata.FIELD] = updated
        else:
            raw.pop(library_upload_metadata.FIELD, None)
        con.execute(
            "UPDATE library_upload_defaults SET settings=? WHERE actor=?",
            (json.dumps(raw), row["actor"]),
        )


def _preset_name_exists(con, kind, name):
    target = _ascii_fold(name)
    return any(
        _ascii_fold(row["name"]) == target
        for row in con.execute("SELECT name FROM workspace_preset WHERE kind=?", (kind,))
    )


def _legacy_watch_exists(con, name):
    target = _ascii_fold(name)
    return any(
        _ascii_fold(row["name"]) == target
        for row in con.execute(
            "SELECT name FROM video_appearance_preset WHERE surface='watch'"
        )
    )


def _metadata_ref_fields(con, kind, name):
    if kind == "embed":
        return {"embed_preset"}
    if kind == "watch":
        fields = {"page_preset"}
        if not _preset_name_exists(con, "theme", name):
            fields.add("theme_preset")
        return fields
    if kind == "theme":
        return set() if _legacy_watch_exists(con, name) else {"theme_preset"}
    return set()


def _cleanup_metadata_refs(con, kind, name):
    fields = _metadata_ref_fields(con, kind, name)
    if fields:
        _update_metadata_refs(con, fields, name)


def delete_legacy_appearance(con, surface, name):
    row = con.execute(
        "SELECT id FROM workspace_preset WHERE kind=? AND (legacy_key=? OR name=?)",
        (surface, _appearance_legacy_key(surface, name), name),
    ).fetchone()
    if row is not None:
        _remove_preset_row(con, row["id"])
    _cleanup_metadata_refs(con, surface, name)


def _rename_metadata_refs(con, kind, old_name, new_name):
    fields = _metadata_ref_fields(con, kind, old_name)
    if fields:
        _update_metadata_refs(con, fields, old_name, new_name)


def _set_default(con, row, body, actor, enforce_sharing):
    _check_revision(row, body)
    password = _password_value(body)
    password_supplied = password is not None
    kind = row["kind"]
    settings = _settings(row)
    requires = bool(row["requires_password"])
    if kind == "review":
        _check_protected_password(body, password, requires)
        previous = _default_preset(con, "review")
        if requires and not password_supplied:
            if not (previous is not None and previous["id"] == row["id"]
                    and previous["default_password_hash"]):
                abort(400, "Enter a new password to save this protected preset as the default.")
        saved, password_hash = _save_review_default(
            con, settings, password_supplied, password,
            not requires and not password_supplied,
        )
        settings = _review_settings(con, saved)
        _clear_legacy_key(con, "review", "review:default", row["id"])
        uid = _update_row(con, row, settings, legacy_key="review:default",
                          requires=bool(password_hash))
        _set_default_row(con, "review", uid, password_hash)
        if (password_hash is None or previous is None or previous["id"] != uid
                or previous["default_password_hash"] != password_hash):
            _set_apply_password_hash(con, uid, password_hash)
    elif kind == "upload":
        protected = requires or settings.get("visibility") == "password"
        _check_protected_password(body, password, protected)
        previous = _default_preset(con, "upload")
        if protected and not password_supplied and not (
                previous is not None and previous["id"] == row["id"]
                and previous["default_password_hash"]):
            abort(400, "Enter a new password to save this protected preset as the default.")
        canonical, password_hash = _save_upload_default(con, actor, settings, body, enforce_sharing)
        _clear_legacy_key(con, "upload", f"upload:{actor}", row["id"])
        uid = _update_row(con, row, canonical, legacy_key=f"upload:{actor}",
                          requires=bool(password_hash))
        _set_default_row(con, "upload", uid, password_hash)
    else:
        _set_default_row(con, kind, row["id"], None)
    return _preset_row(con, row["id"])


def _work(con, read_works, uid):
    if not isinstance(uid, str) or not uid or hidden(con, "work", uid):
        abort(404, "Choose a saved video.")
    work = next((entry for entry in read_works() if entry.get("id") == uid), None)
    if work is None or work.get("asset_type", "video") != "video":
        abort(404, "Choose a saved video.")
    return work


def _folder(con, folder):
    if (not isinstance(folder, str) or not folder or hidden(con, "folder", folder)
            or con.execute("SELECT 1 FROM library_folder WHERE id=?", (folder,)).fetchone() is None):
        abort(404, "Choose a saved folder.")
    return folder


def _folder_work_ids(con, folder):
    rows = con.execute(
        """WITH RECURSIVE tree(id) AS (
               SELECT id FROM library_folder WHERE id=?
               UNION ALL
               SELECT f.id FROM library_folder f JOIN tree t ON f.parent=t.id
           ) SELECT DISTINCT lp.work FROM library_placement lp JOIN tree t ON lp.folder=t.id""",
        (folder,),
    ).fetchall()
    return {row[0] for row in rows if not hidden(con, "work", row[0])}


def _record_apply(con, kind, scope, target, preset_id, password_hash):
    con.execute(
        """INSERT INTO workspace_preset_apply(kind,scope,target,preset_id,password_hash,updated)
           VALUES(?,?,?,?,?,?) ON CONFLICT(kind,scope,target) DO UPDATE SET
           preset_id=excluded.preset_id,password_hash=excluded.password_hash,
           updated=excluded.updated""",
        (kind, scope, target, preset_id, password_hash, time.time()),
    )


def _apply_review_links(con, work_ids, row, body, folder=None):
    password = _password_value(body)
    password_supplied = password is not None
    settings = _settings(row)
    protected = bool(row["requires_password"])
    _check_protected_password(body, password, protected)
    links = []
    if work_ids:
        placeholders = ",".join("?" for _ in work_ids)
        if folder is not None:
            links = con.execute(
                f"""SELECT * FROM review_link WHERE work IN ({placeholders})
                    OR id IN (
                        WITH RECURSIVE tree(id) AS (
                            SELECT id FROM library_folder WHERE id=?
                            UNION ALL
                            SELECT f.id FROM library_folder f JOIN tree t ON f.parent=t.id
                        ) SELECT rf.id FROM review_folder rf
                          JOIN tree t ON rf.folder=t.id
                    ) ORDER BY created""",
                tuple(work_ids) + (folder,),
            ).fetchall()
        else:
            links = con.execute(
                f"SELECT * FROM review_link WHERE work IN ({placeholders}) ORDER BY created",
                tuple(work_ids),
            ).fetchall()
    elif folder is not None:
        links = con.execute(
            """WITH RECURSIVE tree(id) AS (
                   SELECT id FROM library_folder WHERE id=?
                   UNION ALL
                   SELECT f.id FROM library_folder f JOIN tree t ON f.parent=t.id
               ) SELECT rl.* FROM review_link rl JOIN review_folder rf ON rf.id=rl.id
                 JOIN tree t ON rf.folder=t.id ORDER BY rl.created""",
            (folder,),
        ).fetchall()
    fallback_hash = None
    if protected:
        for link in links:
            if link["password_hash"]:
                fallback_hash = link["password_hash"]
                break
        if fallback_hash is None and row["legacy_key"] == "review:default":
            legacy = con.execute(
                "SELECT password_hash FROM review_defaults WHERE id=1"
            ).fetchone()
            fallback_hash = legacy["password_hash"] if legacy is not None else None
        if not password_supplied and fallback_hash is None:
            abort(400, "Enter a password for this protected review preset.")
    if password_supplied:
        password_hash = generate_password_hash(password)
    elif protected:
        password_hash = fallback_hash
    else:
        password_hash = None
    for link in links:
        if password_supplied:
            con.execute(
                """UPDATE review_link SET password_hash=?,allow_download=?,allow_versions=?
                   WHERE id=?""",
                (password_hash, int(settings["allow_download"]),
                 int(settings["allow_versions"]), link["id"]),
            )
        else:
            con.execute(
                "UPDATE review_link SET allow_download=?,allow_versions=? WHERE id=?",
                (int(settings["allow_download"]), int(settings["allow_versions"]), link["id"]),
            )
        review_feedback.save_settings(con, link["id"], settings)
        review_settings.write_appearance(con, link["id"], settings)
    return password_hash if protected else None


def _apply_upload_work(con, action, work, row, body, enforce_sharing):
    uid = work["id"]
    settings = _settings(row)
    privacy = library_privacy.DEFAULTS | {
        key: settings.get(key, default) for key, default in library_privacy.DEFAULTS.items()
    }
    password = _password_value(body)
    protected = bool(row["requires_password"]) or settings.get("visibility") == "password"
    _check_protected_password(body, password, protected)
    if password is not None:
        privacy["password"] = password
    existing = library_privacy.get_privacy(con, uid)
    normalized, password_hash = library_privacy.requested_settings(
        privacy, existing["password_hash"] if existing is not None else None
    )
    enforce_sharing(con, settings=normalized, prior=library_privacy.current_settings(con, uid))
    library_privacy.apply_settings(con, action, work, normalized, password_hash, source="preset")
    library_privacy.apply_pending(con)
    metadata = settings.get(library_upload_metadata.FIELD)
    if isinstance(metadata, dict) and metadata:
        details = {
            key: value for key, value in metadata.items()
            if key in library_upload_metadata.DETAIL_FIELDS
        }
        if details:
            library_details.save_details(
                con, uid, library_details.details_for(con, work) | details
            )
        library_upload_metadata.apply_appearance(con, uid, metadata)
    _record_apply(con, "upload", "work", uid, row["id"], password_hash)


def _apply_upload_folder(con, action, read_works, folder, row, body, enforce_sharing):
    settings = _settings(row)
    privacy = library_privacy.DEFAULTS | {
        key: settings.get(key, default) for key, default in library_privacy.DEFAULTS.items()
    }
    password = _password_value(body)
    protected = bool(row["requires_password"]) or settings.get("visibility") == "password"
    _check_protected_password(body, password, protected)
    if password is not None:
        privacy["password"] = password
    direct = con.execute(
        "SELECT * FROM library_folder_privacy WHERE folder=?", (folder,)
    ).fetchone()
    normalized, password_hash = library_privacy.requested_settings(
        privacy, direct["password_hash"] if direct is not None else None
    )
    prior = _decode_legacy_json(direct["settings"]) if direct is not None else None
    enforce_sharing(
        con, settings=normalized,
        prior=prior if isinstance(prior, dict) else None,
    )
    con.execute(
        """INSERT INTO library_folder_privacy(folder,settings,password_hash) VALUES(?,?,?)
           ON CONFLICT(folder) DO UPDATE SET
           settings=excluded.settings,password_hash=excluded.password_hash""",
        (folder, json.dumps(normalized), password_hash),
    )
    metadata = settings.get(library_upload_metadata.FIELD)
    if not isinstance(metadata, dict):
        metadata = {}
    if library_upload_metadata.FIELD in settings:
        library_upload_metadata.save_folder_defaults(con, folder, metadata)
    works = {entry["id"]: entry for entry in read_works()}
    if metadata:
        for uid in _folder_work_ids(con, folder):
            work = works.get(uid)
            if work is None or work.get("asset_type", "video") != "video":
                continue
            details = {
                key: value for key, value in metadata.items()
                if key in library_upload_metadata.DETAIL_FIELDS
            }
            if details:
                library_details.save_details(
                    con, uid, library_details.details_for(con, work) | details
                )
            direct_appearance = con.execute(
                "SELECT 1 FROM video_appearance WHERE work=? LIMIT 1", (uid,)
            ).fetchone()
            if direct_appearance is None:
                library_upload_metadata.apply_appearance(con, uid, metadata)
    library_folder_privacy.sync_branch(con, action, folder, works, enforce_sharing, folder)
    library_privacy.apply_pending(con)
    _record_apply(con, "upload", "folder", folder, row["id"], password_hash)


def _apply_preset(con, read_works, action, enforce_sharing, row, body):
    _check_revision(row, body)
    scope, target = body.get("scope"), body.get("target")
    if scope not in ("work", "folder"):
        abort(400, "Choose whether to apply this preset to a video or folder.")
    kind, settings = row["kind"], _settings(row)
    password_hash = None
    if scope == "work":
        work = _work(con, read_works, target)
        uid = work["id"]
        if kind == "embed":
            library_appearance.store(con, uid, "embed", settings)
            _record_apply(con, "embed", "work", uid, row["id"], None)
        elif kind == "watch":
            theme = _effective_theme(con, uid)
            snapshot = _apply_theme(settings, theme) if theme is not None else settings
            library_appearance.store(con, uid, "watch", snapshot)
            _record_apply(con, "watch", "work", uid, row["id"], None)
        elif kind == "theme":
            base = library_appearance.read_settings(con, uid, "watch")
            if base is None:
                base = library_appearance.imported_settings(work, "watch")
            if base is None:
                folder = _folder_assignment(con, uid, "watch")
                base = _settings(folder) if folder is not None else None
            if base is None:
                default = _default_preset(con, "watch")
                base = _settings(default) if default is not None else library_appearance.surface_defaults("watch")
            library_appearance.store(con, uid, "watch", _apply_theme(base, settings))
            _record_apply(con, "theme", "work", uid, row["id"], None)
        elif kind == "registration":
            revision = _revision()
            con.execute(
                """INSERT INTO viewer_form(kind,subject,revision,settings) VALUES('video',?,?,?)
                   ON CONFLICT(kind,subject) DO UPDATE SET
                   revision=excluded.revision,settings=excluded.settings""",
                (uid, revision, _encoded(settings)),
            )
            _record_apply(con, "registration", "work", uid, row["id"], None)
        elif kind == "review":
            password_hash = _apply_review_links(con, {uid}, row, body)
            _record_apply(con, "review", "work", uid, row["id"], password_hash)
        elif kind == "upload":
            _apply_upload_work(con, action, work, row, body, enforce_sharing)
    else:
        folder = _folder(con, target)
        if kind in ("embed", "watch", "theme", "registration"):
            _record_apply(con, kind, "folder", folder, row["id"], None)
        elif kind == "review":
            password_hash = _apply_review_links(
                con, _folder_work_ids(con, folder), row, body, folder=folder
            )
            _record_apply(con, "review", "folder", folder, row["id"], password_hash)
        elif kind == "upload":
            _apply_upload_folder(con, action, read_works, folder, row, body, enforce_sharing)
    return dict(applied=True, kind=kind, scope=scope, target=target, preset_id=row["id"])


def _create_preset(con, body, actor, enforce_sharing):
    kind = body.get("kind")
    if kind not in KINDS:
        abort(400, "Choose a supported preset kind.")
    name = _check_name(body.get("name"))
    raw = _scrub_input(body.get("settings"))
    if not isinstance(raw, dict):
        abort(400, "Choose valid preset settings.")
    settings = _normalize(con, kind, raw)
    if con.execute(
            "SELECT 1 FROM workspace_preset WHERE kind=? AND name=?", (kind, name)
    ).fetchone() is not None:
        abort(409, "A preset with this name already exists for this kind.")
    if "requires_new_password" in body and type(body["requires_new_password"]) is not bool:
        abort(400, "Choose whether this preset requires a new password.")
    default = body.get("default", body.get("set_default", False))
    if type(default) is not bool:
        abort(400, "Choose whether this preset is the workspace default.")
    password = _password_value(body)
    requires = bool(body.get("requires_new_password", False))
    if kind == "review":
        requires = requires or password is not None
    elif kind == "upload":
        requires = requires or settings.get("visibility") == "password" or password is not None
    else:
        requires = False
    uid = uuid.uuid4().hex
    now = time.time()
    legacy_key = None
    if kind in ("embed", "watch"):
        _mirror_appearance(con, kind, name, settings)
        legacy_key = _appearance_legacy_key(kind, name)
    elif kind == "registration":
        _mirror_registration(con, name, settings)
        legacy_key = _registration_legacy_key(name)
    con.execute(
        """INSERT INTO workspace_preset(id,kind,name,settings,revision,legacy_key,
           requires_password,created,updated) VALUES(?,?,?,?,?,?,?,?,?)""",
        (uid, kind, name, _encoded(settings), _revision(), legacy_key,
         int(requires), now, now),
    )
    row = _preset_row(con, uid)
    if default:
        row = _set_default(con, row, body, actor, enforce_sharing)
    return row


def _update_preset(con, row, body, actor, enforce_sharing):
    _check_revision(row, body)
    kind = row["kind"]
    if "kind" in body and body["kind"] != kind:
        abort(400, "Preset kind cannot be changed.")
    old_name = row["name"]
    name = _check_name(body["name"]) if "name" in body else old_name
    if "settings" in body:
        raw = _scrub_input(body["settings"])
        if not isinstance(raw, dict):
            abort(400, "Choose valid preset settings.")
        settings = _normalize(con, kind, raw)
    else:
        settings = _settings(row)
    if "requires_new_password" in body and type(body["requires_new_password"]) is not bool:
        abort(400, "Choose whether this preset requires a new password.")
    password = _password_value(body)
    password_supplied = password is not None
    if name != old_name and con.execute(
            "SELECT 1 FROM workspace_preset WHERE kind=? AND name=? AND id<>?",
            (kind, name, row["id"]),
    ).fetchone() is not None:
        abort(409, "A preset with this name already exists for this kind.")
    is_default = _default_id(con, kind) == row["id"]
    requires = bool(row["requires_password"])
    if kind in ("embed", "watch", "theme", "registration"):
        requires = False
    elif kind == "review":
        if "requires_new_password" in body:
            requires = body["requires_new_password"]
        if password_supplied:
            requires = True
        _check_protected_password(
            body, password, bool(row["requires_password"]) or requires
        )
    elif kind == "upload":
        old_settings = _settings(row)
        requires = settings.get("visibility") == "password"
        if "requires_new_password" in body:
            requires = body["requires_new_password"]
        elif row["requires_password"] and settings.get("visibility") == old_settings.get("visibility"):
            requires = True
        _check_protected_password(
            body, password,
            bool(row["requires_password"]) or requires
            or settings.get("visibility") == "password",
        )

    if kind in ("embed", "watch"):
        _mirror_appearance(con, kind, name, settings, old_name=old_name)
        if name != old_name:
            _rename_metadata_refs(con, kind, old_name, name)
        _update_row(con, row, settings, name=name,
                    legacy_key=_appearance_legacy_key(kind, name), requires=False)
    elif kind == "registration":
        _mirror_registration(con, name, settings, old_name=old_name)
        _update_row(con, row, settings, name=name,
                    legacy_key=_registration_legacy_key(name), requires=False)
    elif kind == "theme":
        if name != old_name:
            _rename_metadata_refs(con, "theme", old_name, name)
        _update_row(con, row, settings, name=name, requires=False)
    elif kind == "review" and is_default:
        previous = _default_preset(con, "review")
        if requires and not password_supplied:
            if not (previous is not None and previous["id"] == row["id"]
                    and previous["default_password_hash"]):
                abort(400, "Enter a new password for this protected review preset.")
        saved, password_hash = _save_review_default(
            con, settings, password_supplied, password,
            body.get("requires_new_password") is False and not password_supplied,
        )
        saved = _review_settings(con, saved)
        _clear_legacy_key(con, "review", "review:default", row["id"])
        uid = _update_row(con, row, saved, name=name, legacy_key="review:default",
                          requires=bool(password_hash))
        _set_default_row(con, "review", uid, password_hash)
        if (password_hash is None or previous is None or previous["id"] != uid
                or previous["default_password_hash"] != password_hash):
            _set_apply_password_hash(con, uid, password_hash)
    elif kind == "upload" and is_default:
        canonical, password_hash = _save_upload_default(
            con, actor, settings, body, enforce_sharing
        )
        _clear_legacy_key(con, "upload", f"upload:{actor}", row["id"])
        uid = _update_row(con, row, canonical, name=name,
                          legacy_key=f"upload:{actor}", requires=bool(password_hash))
        _set_default_row(con, "upload", uid, password_hash)
    elif kind == "review":
        _update_row(con, row, settings, name=name, requires=requires)
        if not requires:
            _set_apply_password_hash(con, row["id"], None)
        elif password_supplied:
            _set_apply_password_hash(con, row["id"], generate_password_hash(password))
    else:
        _update_row(con, row, settings, name=name, requires=requires)
    return _preset_row(con, row["id"])


def _duplicate_preset(con, row, body):
    _check_revision(row, body)
    kind = row["kind"]
    name = _check_name(body["name"]) if body.get("name") is not None else _copy_name(
        con, kind, row["name"]
    )
    if con.execute(
            "SELECT 1 FROM workspace_preset WHERE kind=? AND name=?", (kind, name)
    ).fetchone() is not None:
        abort(409, "A preset with this name already exists for this kind.")
    settings = _settings(row)
    legacy_key = None
    if kind in ("embed", "watch"):
        _mirror_appearance(con, kind, name, settings)
        legacy_key = _appearance_legacy_key(kind, name)
    elif kind == "registration":
        _mirror_registration(con, name, settings)
        legacy_key = _registration_legacy_key(name)
    uid = uuid.uuid4().hex
    now = time.time()
    con.execute(
        """INSERT INTO workspace_preset(id,kind,name,settings,revision,legacy_key,
           requires_password,created,updated) VALUES(?,?,?,?,?,?,?,?,?)""",
        (uid, kind, name, _encoded(settings), _revision(), legacy_key,
         row["requires_password"], now, now),
    )
    return _preset_row(con, uid)


def _delete_preset(con, row, actor):
    kind, name = row["kind"], row["name"]
    default = con.execute(
        "SELECT preset_id FROM workspace_preset_default WHERE kind=?", (kind,)
    ).fetchone()
    was_default = bool(default and default["preset_id"] == row["id"])
    con.execute("DELETE FROM workspace_preset_apply WHERE preset_id=?", (row["id"],))
    con.execute("DELETE FROM workspace_preset_default WHERE preset_id=?", (row["id"],))
    if kind in ("embed", "watch"):
        con.execute(
            "DELETE FROM video_appearance_preset WHERE surface=? AND name=?", (kind, name)
        )
        _cleanup_metadata_refs(con, kind, name)
    elif kind == "theme":
        _cleanup_metadata_refs(con, kind, name)
    elif kind == "registration":
        con.execute("DELETE FROM viewer_form_preset WHERE name=?", (name,))
    elif kind == "review":
        if was_default or row["legacy_key"] == "review:default":
            con.execute("DELETE FROM review_defaults WHERE id=1")
    elif kind == "upload":
        legacy = row["legacy_key"] or ""
        if legacy.startswith("upload:"):
            con.execute(
                "DELETE FROM library_upload_defaults WHERE actor=?",
                (legacy.split(":", 1)[1],),
            )
        elif was_default:
            con.execute("DELETE FROM library_upload_defaults WHERE actor=?", (actor,))
    con.execute("DELETE FROM workspace_preset WHERE id=?", (row["id"],))


def _export_preset(con, row):
    record = dict(
        name=row["name"],
        settings=_scrub(_settings(row)),
        requires_new_password=bool(row["requires_password"]),
    )
    if row["kind"] == "upload" and record["settings"].get("visibility") == "password":
        record["requires_new_password"] = True
    package = workspace_preset_import.package_for(con, ASSET_KINDS[row["kind"]], record)
    package["kind"] = row["kind"]
    return package


def _import_kind(body, record):
    kind = body.get("kind", record.get("kind"))
    if kind == workspace_preset_import.APPEARANCE:
        surface = record.get("surface") or body.get("surface")
        if surface not in library_appearance.SURFACES:
            abort(400, "Choose a watch or embed appearance preset.")
        return surface
    mapping = {
        workspace_preset_import.REGISTRATION: "registration",
        workspace_preset_import.REVIEW: "review",
        workspace_preset_import.UPLOAD: "upload",
    }
    if kind in mapping:
        return mapping[kind]
    if kind in KINDS:
        return kind
    abort(400, "Choose a CuePorch preset file.")


def _import_preset(con, body, actor, enforce_sharing):
    record = body.get("record")
    if not isinstance(record, dict) or not isinstance(record.get("settings"), dict):
        abort(400, "Choose a portable preset record.")
    replace = body.get("replace", False)
    if type(replace) is not bool:
        abort(400, "Choose whether to replace an existing preset.")
    kind = _import_kind(body, record)
    raw = _scrub_input(record["settings"], "Choose a portable preset record.")
    name = _check_name(record.get("name") or body.get("name"))
    package = body if ("version" in body or "assets" in body) else None
    requires_record = record.get("requires_new_password")
    if kind in ("review", "upload") and type(requires_record) is not bool:
        abort(400, "Include the preset's password requirement.")
    password = _password_value(body)
    password_supplied = password is not None
    if package is not None:
        workspace_preset_import.restore_assets(con, ASSET_KINDS[kind], raw, package)
    settings = _normalize(con, kind, raw)

    existing = con.execute(
        "SELECT * FROM workspace_preset WHERE kind=? AND name=?", (kind, name)
    ).fetchone()
    default = _default_preset(con, kind)
    existing_is_default = bool(existing and default and default["id"] == existing["id"])
    if "default" in body:
        if type(body["default"]) is not bool:
            abort(400, "Choose whether this preset is the workspace default.")
        make_default = body["default"]
    elif "set_default" in body:
        if type(body["set_default"]) is not bool:
            abort(400, "Choose whether this preset is the workspace default.")
        make_default = body["set_default"]
    elif kind in ("review", "upload"):
        make_default = existing_is_default if existing is not None else default is None
    else:
        make_default = False
    make_default = make_default or existing_is_default
    if kind in ("review", "upload"):
        protected = bool(requires_record) or (
            kind == "upload" and settings.get("visibility") == "password"
        )
        if protected and make_default and not password_supplied:
            abort(400, "Enter a new password to import this protected preset.")
    if existing is not None and not replace:
        if kind in ("review", "upload") and make_default and default is not None:
            abort(409, "Defaults are already saved here. Approve replacing them before importing.")
        if _settings(existing) != settings:
            abort(409, "A preset with this name already exists. Approve replacing it before importing.")
    if kind in ("review", "upload") and make_default and default is not None:
        if not replace:
            abort(409, "Defaults are already saved here. Approve replacing them before importing.")

    uid = existing["id"] if existing is not None else uuid.uuid4().hex
    now = time.time()
    if kind in ("embed", "watch", "theme", "registration"):
        legacy_key = None
        if kind in ("embed", "watch"):
            legacy_key = _appearance_legacy_key(kind, name)
            _mirror_appearance(con, kind, name, settings,
                               old_name=existing["name"] if existing is not None else None)
        elif kind == "registration":
            legacy_key = _registration_legacy_key(name)
            _mirror_registration(con, name, settings,
                                 old_name=existing["name"] if existing is not None else None)
        if existing is None:
            con.execute(
                """INSERT INTO workspace_preset(id,kind,name,settings,revision,legacy_key,
                   requires_password,created,updated) VALUES(?,?,?,?,?,?,0,?,?)""",
                (uid, kind, name, _encoded(settings), _revision(), legacy_key, now, now),
            )
        else:
            con.execute(
                """UPDATE workspace_preset SET name=?,settings=?,revision=?,legacy_key=?,
                   requires_password=0,updated=? WHERE id=?""",
                (name, _encoded(settings), _revision(), legacy_key, now, uid),
            )
        if make_default:
            _set_default_row(con, kind, uid, None)
    elif kind == "review":
        if make_default:
            saved, password_hash = _save_review_default(
                con, settings, password_supplied, password,
                not requires_record and not password_supplied,
            )
            saved = _review_settings(con, saved)
            _clear_legacy_key(con, "review", "review:default", uid)
            if existing is None:
                con.execute(
                    """INSERT INTO workspace_preset(id,kind,name,settings,revision,legacy_key,
                       requires_password,created,updated) VALUES(?,?,?,?,?,?,?,?,?)""",
                    (uid, kind, name, _encoded(saved), _revision(), "review:default",
                     int(bool(password_hash)), now, now),
                )
            else:
                con.execute(
                    """UPDATE workspace_preset SET name=?,settings=?,revision=?,legacy_key=?,
                       requires_password=?,updated=? WHERE id=?""",
                    (name, _encoded(saved), _revision(), "review:default",
                     int(bool(password_hash)), now, uid),
                )
            _set_default_row(con, "review", uid, password_hash)
            if (password_hash is None or default is None or default["id"] != uid
                    or default["default_password_hash"] != password_hash):
                _set_apply_password_hash(con, uid, password_hash)
        else:
            requires = int(bool(requires_record))
            if existing is None:
                con.execute(
                    """INSERT INTO workspace_preset(id,kind,name,settings,revision,legacy_key,
                       requires_password,created,updated) VALUES(?,?,?,?,?,NULL,?,?,?)""",
                    (uid, kind, name, _encoded(settings), _revision(), requires, now, now),
                )
            else:
                con.execute(
                    """UPDATE workspace_preset SET name=?,settings=?,revision=?,requires_password=?,
                       updated=? WHERE id=?""",
                    (name, _encoded(settings), _revision(), requires, now, uid),
                )
                if not requires:
                    _set_apply_password_hash(con, uid, None)
    else:
        if make_default:
            canonical, password_hash = _save_upload_default(
                con, actor, settings, body, enforce_sharing
            )
            legacy_key = f"upload:{actor}"
            _clear_legacy_key(con, "upload", legacy_key, uid)
            requires = int(bool(password_hash))
            if existing is None:
                con.execute(
                    """INSERT INTO workspace_preset(id,kind,name,settings,revision,legacy_key,
                       requires_password,created,updated) VALUES(?,?,?,?,?,?,?,?,?)""",
                    (uid, kind, name, _encoded(canonical), _revision(), legacy_key,
                     requires, now, now),
                )
            else:
                con.execute(
                    """UPDATE workspace_preset SET name=?,settings=?,revision=?,legacy_key=?,
                       requires_password=?,updated=? WHERE id=?""",
                    (name, _encoded(canonical), _revision(), legacy_key, requires, now, uid),
                )
            _set_default_row(con, "upload", uid, password_hash)
        else:
            requires = int(bool(requires_record) or settings.get("visibility") == "password")
            if existing is None:
                con.execute(
                    """INSERT INTO workspace_preset(id,kind,name,settings,revision,legacy_key,
                       requires_password,created,updated) VALUES(?,?,?,?,?,NULL,?,?,?)""",
                    (uid, kind, name, _encoded(settings), _revision(), requires, now, now),
                )
            else:
                con.execute(
                    """UPDATE workspace_preset SET name=?,settings=?,revision=?,requires_password=?,
                       updated=? WHERE id=?""",
                    (name, _encoded(settings), _revision(), requires, now, uid),
                )
    row = _preset_row(con, uid)
    serialized = _serialize(con, row)
    return dict(serialized, imported=kind, preset=serialized)


def _mutation_body(origin):
    secure = secure_site(origin)
    if request.headers.get("X-CuePorch-Team") != "1":
        abort(403)
    same_origin(secure)
    if request.is_json:
        body = request.get_json()
        if not isinstance(body, dict):
            abort(400)
        return body
    return {}


def register(app, tx, staff, credential_owner, origin, enforce_sharing,
             read_library_works, action):
    @app.get("/team/presets")
    def workspace_presets_page():
        return private(render_template("workspace_presets.html",
                                       team=request.args.get("team") == "1"))

    @app.get("/api/presets")
    def list_workspace_presets():
        same_origin(secure_site(origin))
        with tx(write=False) as con:
            credential_owner(con, touch=False)
            kind = request.args.get("kind")
            if kind is not None and kind not in KINDS:
                abort(400, "Choose a supported preset kind.")
            query = "SELECT * FROM workspace_preset"
            params = ()
            if kind is not None:
                query += " WHERE kind=?"
                params = (kind,)
            query += " ORDER BY kind, name COLLATE NOCASE, id"
            rows = con.execute(query, params).fetchall()
            defaults = {
                row["kind"]: row["preset_id"]
                for row in con.execute("SELECT kind,preset_id FROM workspace_preset_default")
            }
            return private(dict(
                presets=[_serialize(con, row) for row in rows],
                kinds=list(KINDS),
                defaults=defaults,
            ))

    @app.get("/api/presets/<uid>")
    def get_workspace_preset(uid):
        same_origin(secure_site(origin))
        with tx(write=False) as con:
            credential_owner(con, touch=False)
            return private(_serialize(con, _preset_row(con, uid)))

    @app.post("/api/presets")
    def create_workspace_preset():
        actor = credential_owner()
        request.max_content_length = workspace_preset_import.PRESET_BYTES
        body = json_mutation(secure_site(origin), "X-CuePorch-Team")
        with tx() as con:
            sync_from_legacy(con, actor)
            row = _create_preset(con, body, actor, enforce_sharing)
            return private(_serialize(con, row), 201)

    @app.put("/api/presets/<uid>")
    def update_workspace_preset(uid):
        actor = credential_owner()
        request.max_content_length = workspace_preset_import.PRESET_BYTES
        body = json_mutation(secure_site(origin), "X-CuePorch-Team")
        with tx() as con:
            sync_from_legacy(con, actor)
            row = _update_preset(con, _preset_row(con, uid), body, actor, enforce_sharing)
            return private(_serialize(con, row))

    @app.delete("/api/presets/<uid>")
    def delete_workspace_preset(uid):
        actor = credential_owner()
        request.max_content_length = 16384
        body = _mutation_body(origin)
        with tx() as con:
            sync_from_legacy(con, actor)
            row = _preset_row(con, uid)
            _check_revision(row, body)
            _delete_preset(con, row, actor)
        return private("", 204)

    @app.post("/api/presets/<uid>/duplicate")
    def duplicate_workspace_preset(uid):
        actor = credential_owner()
        request.max_content_length = workspace_preset_import.PRESET_BYTES
        body = json_mutation(secure_site(origin), "X-CuePorch-Team")
        with tx() as con:
            sync_from_legacy(con, actor)
            row = _duplicate_preset(con, _preset_row(con, uid), body)
            return private(_serialize(con, row), 201)

    @app.post("/api/presets/<uid>/default")
    def default_workspace_preset(uid):
        actor = credential_owner()
        request.max_content_length = workspace_preset_import.PRESET_BYTES
        body = json_mutation(secure_site(origin), "X-CuePorch-Team")
        with tx() as con:
            sync_from_legacy(con, actor)
            row = _set_default(con, _preset_row(con, uid), body, actor, enforce_sharing)
            return private(_serialize(con, row))

    @app.post("/api/presets/<uid>/apply")
    def apply_workspace_preset(uid):
        actor = credential_owner()
        request.max_content_length = workspace_preset_import.PRESET_BYTES
        body = json_mutation(secure_site(origin), "X-CuePorch-Team")
        with tx() as con:
            sync_from_legacy(con, actor)
            row = _preset_row(con, uid)
            result = _apply_preset(con, read_library_works, action, enforce_sharing, row, body)
            result["preset"] = _serialize(con, _preset_row(con, uid))
            return private(result)

    @app.get("/api/presets/<uid>/export")
    def export_workspace_preset(uid):
        same_origin(secure_site(origin))
        with tx(write=False) as con:
            credential_owner(con, touch=False)
            return private(_export_preset(con, _preset_row(con, uid)))

    @app.post("/api/presets/import")
    def import_workspace_preset():
        actor = credential_owner()
        request.max_content_length = workspace_preset_import.TRANSFER_BYTES
        body = json_mutation(secure_site(origin), "X-CuePorch-Team")
        with tx() as con:
            sync_from_legacy(con, actor)
            return private(_import_preset(con, body, actor, enforce_sharing))
