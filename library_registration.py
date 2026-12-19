"""Accountless local viewer registration and operator-managed form data."""

import csv
from datetime import datetime, timezone
import hashlib
from io import StringIO
import json
import re
import sqlite3
import time
import uuid

from flask import Response, abort, current_app, make_response, render_template, request
from werkzeug.exceptions import HTTPException

from library_appearance import brand_image
from library_interactivity import image_id, text_field, web_link
import registration_csv
import registration_locale
import safe_json
import vimeo_registration_history


SCHEMA = """
CREATE TABLE IF NOT EXISTS viewer_form(
 kind TEXT NOT NULL, subject TEXT NOT NULL, revision TEXT NOT NULL, settings TEXT NOT NULL,
 PRIMARY KEY(kind,subject));
CREATE TABLE IF NOT EXISTS viewer_registrant(
 kind TEXT NOT NULL, subject TEXT NOT NULL, email_key TEXT NOT NULL, email TEXT NOT NULL,
 registered REAL NOT NULL, answers TEXT NOT NULL, PRIMARY KEY(kind,subject,email_key));
CREATE TABLE IF NOT EXISTS viewer_form_preset(
 name TEXT PRIMARY KEY COLLATE NOCASE, settings TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS vimeo_account_form(
 account TEXT PRIMARY KEY, revision TEXT NOT NULL, source_uri TEXT NOT NULL,
 settings TEXT NOT NULL, source_enabled INTEGER, updated REAL NOT NULL);
CREATE TABLE IF NOT EXISTS vimeo_registration_history(
 work TEXT NOT NULL, row_key TEXT NOT NULL, row_json TEXT NOT NULL,
 PRIMARY KEY(work,row_key));
CREATE TABLE IF NOT EXISTS viewer_registration_import(
 token TEXT PRIMARY KEY, kind TEXT NOT NULL, subject TEXT NOT NULL, created REAL NOT NULL);
CREATE TABLE IF NOT EXISTS viewer_registration_import_entry(
 token TEXT NOT NULL, registrant_rowid INTEGER NOT NULL, registered REAL NOT NULL,
 email_digest TEXT NOT NULL, answers_digest TEXT NOT NULL,
 PRIMARY KEY(token,registrant_rowid));
CREATE TABLE IF NOT EXISTS viewer_showcase_watch_permission(
 id TEXT PRIMARY KEY, showcase TEXT NOT NULL, email_key TEXT NOT NULL,
 registered REAL NOT NULL, UNIQUE(showcase,email_key));
CREATE TABLE IF NOT EXISTS viewer_showcase_watch_sample(
 session TEXT PRIMARY KEY REFERENCES video_analytics_session(id) ON DELETE CASCADE,
 permission TEXT NOT NULL REFERENCES viewer_showcase_watch_permission(id) ON DELETE CASCADE);
CREATE INDEX IF NOT EXISTS viewer_showcase_watch_sample_permission ON viewer_showcase_watch_sample(permission);
"""
UTM_FIELDS = ("utm_source", "utm_campaign", "utm_term", "utm_content", "utm_medium")
DEFAULT = dict(enabled=False, heading="Register to watch", description="", privacy_url="",
               first_name="optional", last_name="optional", fields=[], collect_utm=False, layout="single",
               attendance_analytics=False, translations={}, timing="before", time_seconds=0)
DEFAULT_APPEARANCE = dict(alignment="center", logo=None, background_image=None,
                          background="#e7eee5", overlay="#ffffff", opacity=25)
FORM_TYPES = ("text", "select", "checkbox", "description", "hidden")
FORM_CONSENTS = ("mailchimp_form_consent", "constant_contact_form_consent", "campaign_monitor_form_consent",
                 "keap_form_consent", "salesforce_form_consent", "hubspot_form_consent", "marketo_form_consent")
EMAIL = re.compile(r"[^\s@]+@[^\s@]+\.[^\s@]+")


def import_digest(value):
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def configured(settings):
    if not isinstance(settings, dict):
        settings = {}
    appearance = settings.get("appearance")
    if not isinstance(appearance, dict):
        appearance = {}
    return DEFAULT | settings | {"appearance": DEFAULT_APPEARANCE | appearance}


def read_form(con, kind, subject):
    row = con.execute("SELECT revision,settings FROM viewer_form WHERE kind=? AND subject=?",
                      (kind, subject)).fetchone()
    if row:
        return row["revision"], configured(safe_json.loads(row["settings"]))
    if kind == "video":
        try:
            import unified_presets
            found = unified_presets.registration_for_work(con, subject)
        except sqlite3.OperationalError:
            found = None
        if found is not None:
            settings, revision = found
            return revision, configured(settings)
    return None, configured({})


def active(con, kind, subject):
    revision, settings = read_form(con, kind, subject)
    return dict(settings, revision=revision) if settings["enabled"] else None


def validation(body, kind="video"):
    if not isinstance(body, dict) or any(type(body.get(key)) is not bool for key in ("enabled", "collect_utm")):
        abort(422, "Choose valid registration settings.")
    result = {key: body[key] for key in ("enabled", "collect_utm")}
    analytics = body.get("attendance_analytics", False)
    if type(analytics) is not bool:
        abort(422, "Choose whether to offer attendee watch-time sharing.")
    result["attendance_analytics"] = kind in ("event", "showcase") and analytics
    for field in ("first_name", "last_name"):
        if body.get(field) not in ("off", "optional", "required"):
            abort(422, "Choose which name fields to ask for.")
        result[field] = body[field]
    result["heading"] = text_field(body.get("heading"), "a form heading", 80, True)
    result["description"] = text_field(body.get("description", ""), "a form description", 1000)
    result["privacy_url"] = web_link(body.get("privacy_url", ""))
    layout = body.get("layout", "single")
    if layout not in ("single", "steps"):
        abort(422, "Choose a registration layout.")
    result["layout"] = layout
    timing = body.get("timing", "before")
    if timing not in ("before", "during", "after") or (kind != "video" and timing != "before"):
        abort(422, "Choose a supported registration timing.")
    point = body.get("time_seconds", 0)
    if timing == "during" and (type(point) is not int or not 1 <= point <= 86400):
        abort(422, "Enter the time to show registration in whole seconds.")
    result.update(timing=timing, time_seconds=point if timing == "during" else 0)
    raw = body.get("appearance", {})
    if not isinstance(raw, dict):
        abort(422, "Choose a registration appearance.")
    appearance = {name: raw.get(name, value) for name, value in DEFAULT_APPEARANCE.items()}
    if appearance["alignment"] not in ("start", "center", "end"):
        abort(422, "Choose a registration form alignment.")
    if type(appearance["opacity"]) is not int or not 0 <= appearance["opacity"] <= 100:
        abort(422, "Choose an overlay opacity from 0 to 100.")
    for name in ("background", "overlay"):
        color = appearance[name]
        if not isinstance(color, str) or not re.fullmatch(r"#[a-fA-F0-9]{6}", color):
            abort(422, "Use six-digit hexadecimal colors.")
    result["appearance"] = appearance
    custom = body.get("fields")
    if not isinstance(custom, list) or len(custom) > 20:
        abort(422, "A registration form can have up to 20 custom fields.")
    fields = []
    keys = set()
    parameters = set()
    for entry in custom:
        if not isinstance(entry, dict) or entry.get("type") not in FORM_TYPES:
            abort(422, "Choose a supported field type.")
        key, field_type = entry.get("id"), entry["type"]
        if not isinstance(key, str) or not re.fullmatch(r"field_[a-z0-9_]{1,25}", key) or key in keys:
            abort(422, "Each custom field needs a unique identifier.")
        keys.add(key)
        limit = 1000 if kind == "event" and field_type in ("text", "checkbox", "description") else 240
        label = text_field(entry.get("label"), "a field label", limit, True)
        required = entry.get("required", False) if field_type not in ("description", "hidden") else False
        if type(required) is not bool:
            abort(422, "Choose whether the field is required.")
        choices = []
        if field_type == "select":
            options = entry.get("options")
            if not isinstance(options, list) or not 1 <= len(options) <= 25:
                abort(422, "A dropdown needs one to 25 choices.")
            choices = [text_field(option, "a dropdown choice", 80, True) for option in options]
            if len(set(choices)) != len(choices):
                abort(422, "Use distinct dropdown choices.")
        field = dict(id=key, type=field_type, label=label, required=required, options=choices)
        if field_type == "checkbox":
            field["link"] = web_link(entry.get("link", ""))
        if field_type == "hidden":
            parameter = entry.get("parameter")
            if (not isinstance(parameter, str) or not re.fullmatch(r"[a-z][a-z0-9_]{0,39}", parameter)
                    or parameter in parameters):
                abort(422, "Enter a unique hidden field parameter using lowercase letters, digits and underscores.")
            parameters.add(parameter)
            field["parameter"] = parameter
            field["default_value"] = text_field(entry.get("default_value", ""), "a hidden field default", 250)
        fields.append(field)
    return dict(result, fields=fields, translations=registration_locale.validate(body.get("translations", {}), fields))


def validate_preset(settings):
    if not isinstance(settings, dict):
        abort(422, "Choose valid registration settings.")
    if not isinstance(settings.get("appearance", {}), dict):
        abort(422, "Choose a registration appearance.")
    configured_settings = configured(settings)
    if configured_settings.get("attendance_analytics"):
        return validation(configured_settings, "event")
    try:
        return validation(configured_settings, "video")
    except HTTPException as video_error:
        try:
            return validation(configured_settings, "event")
        except HTTPException:
            raise video_error


def check_images(con, settings):
    appearance = settings["appearance"]
    for name in ("logo", "background_image"):
        appearance[name] = image_id(con, appearance[name])


def presentation(con, form, sign_on=None, language=None, *, mailchimp_target=None):
    appearance = form["appearance"]
    selected, catalogue = registration_locale.choices(form, language)
    offers = {}
    if mailchimp_target:
        kind, uid, scope = mailchimp_target
        for name in FORM_CONSENTS:
            provider = current_app.extensions.get(name)
            if provider:
                offers[name] = provider.offer(con, kind, uid, form, scope)
                if name == "salesforce_form_consent" and offers[name]:
                    offers["salesforce_related_fields"] = provider.offers_related_fields(con, kind, uid, form)
    return dict(form, logo_src=brand_image(con, appearance["logo"]),
                background_src=brand_image(con, appearance["background_image"]),
                language=selected, text=catalogue[selected], catalogue=catalogue,
                can_sign_on=bool(current_app.extensions["registration_sign_on"].relay), sign_on=sign_on,
                **offers)


def admit(con, kind, uid, form, scope, occurrence=None, on_record=None, on_verified=None):
    if request.form.get("registration_action"):
        return current_app.extensions["registration_sign_on"].attempt(con, kind, uid, form, scope, occurrence, on_verified)
    if on_record is None and kind in ("video", "showcase"):
        captures = []
        for name in FORM_CONSENTS:
            provider = current_app.extensions.get(name)
            if provider:
                capture = provider.capture(con, kind, uid, form, scope, request.form.get(name, ""))
                if capture is not None:
                    captures.append(capture)
        if captures:
            def on_record(*args, **kwargs):
                for capture in captures:
                    capture(*args, **kwargs)
    error = enroll(con, kind, uid, form, request.form, request.args, on_record=on_record)
    return error is None, None, error


def answers_from(definition, fields):
    values = {}
    for field in ("first_name", "last_name"):
        mode = definition[field]
        if mode == "off":
            continue
        name = fields.get(field, "").strip()
        if len(name) > 80 or (mode == "required" and not name):
            return "Enter the required name fields.", {}
        values[field] = name
    for field in definition["fields"]:
        key, form_type = field["id"], field["type"]
        if form_type in ("description", "hidden"):
            continue
        answer = fields.get(key, "").strip()
        if form_type == "checkbox":
            value = answer == "yes"
            if field["required"] and not value:
                return "Check the required boxes.", {}
        else:
            value = answer
            if field["required"] and not value:
                return "Complete all required fields.", {}
            if form_type == "select" and value and value not in field["options"]:
                return "Choose an option from the form.", {}
            if form_type == "text" and len(value) > 50:
                return "Use up to 50 characters in each text response.", {}
        values[key] = value
    return None, values


def meets_current_requirements(form, saved):
    required = dict(form, fields=[field for field in form["fields"] if field["required"]])
    for name in ("first_name", "last_name"):
        if required[name] != "required":
            required[name] = "off"
    values = {key: "yes" if value is True else value for key, value in saved.items()
              if isinstance(value, str) or value is True}
    error, _ = answers_from(required, values)
    return error is None


def enroll(con, kind, subject, definition, fields, query, *, replace=False, on_record=None):
    address = fields.get("email", "").strip()
    if len(address) > 254 or not EMAIL.fullmatch(address):
        return "Enter a valid email address."
    error, values = answers_from(definition, fields)
    if error:
        return error
    if definition["collect_utm"]:
        for key in UTM_FIELDS:
            value = query.get(key, "")[:250]
            if value:
                values[key] = value
    for field in definition["fields"]:
        if field["type"] == "hidden":
            values[field["id"]] = query.get("reg_" + field["parameter"], field["default_value"])[:250]
    address_key = address.casefold()
    conflict = ("DO UPDATE SET email=excluded.email,answers=excluded.answers" if replace else "DO NOTHING")
    con.execute("INSERT INTO viewer_registrant VALUES(?,?,?,?,?,?) ON CONFLICT(kind,subject,email_key) " + conflict,
                (kind, subject, address_key, address, time.time(), json.dumps(values)))
    if on_record:
        on_record(address, values)
    return None


def import_registrants(con, kind, uid):
    request.max_content_length = registration_csv.MAX_BYTES + 32768
    token = (request.form.get("undo_token") or "").strip()
    if token:
        return undo_import(con, kind, uid, token)
    headers, rows = registration_csv.read_file(request.files.get("attendees"))
    revision, settings = read_form(con, kind, uid)
    available = [field for field in registration_csv.destinations(settings)
                 if field.get("type") not in ("hidden", "description")]
    if request.form.get("preview") == "1":
        return dict(headers=headers, fields=available,
                    mapping=registration_csv.suggested(available, headers),
                    rows=len(rows), revision=revision or "")
    if request.form.get("revision") != (revision or ""):
        abort(409, "The registration form changed. Reopen the CSV mapping.")
    assigned = registration_csv.mapping(request.form.get("mapping"), available, headers)
    contacts = {}
    for line, cells in rows:
        fields = registration_csv.attendee_fields(line, cells, assigned)
        email = fields.get("email", "").strip()
        if not email:
            abort(422, "CSV line %d: email is required." % line)
        contacts[email.casefold()] = (line, fields)
    added = 0
    undo_token = None
    for line, fields in contacts.values():
        email_key = fields['email'].casefold()
        prior = con.execute(
            'SELECT 1 FROM viewer_registrant WHERE kind=? AND subject=? AND email_key=?',
            (kind, uid, email_key)).fetchone() is not None
        error = enroll(con, kind, uid, settings, fields, {}, on_record=None)
        if error:
            abort(422, 'CSV line %d: %s' % (line, error))
        if not prior:
            added += 1
            if undo_token is None:
                undo_token = uuid.uuid4().hex
                con.execute(
                    'INSERT INTO viewer_registration_import VALUES(?,?,?,?)',
                    (undo_token, kind, uid, time.time()))
            row = con.execute(
                'SELECT rowid,email,registered,answers FROM viewer_registrant '
                'WHERE kind=? AND subject=? AND email_key=?',
                (kind, uid, email_key)).fetchone()
            con.execute(
                'INSERT INTO viewer_registration_import_entry '
                '(token,registrant_rowid,registered,email_digest,answers_digest) '
                'VALUES(?,?,?,?,?)',
                (undo_token, row['rowid'], row['registered'], import_digest(row['email']),
                 import_digest(row['answers'])))
    result = dict(added=added, existing=len(contacts) - added,
                  duplicates=len(rows) - len(contacts))
    if added:
        result['undo_token'] = undo_token
    return result


def undo_import(con, kind, subject, token):
    receipt = con.execute(
        'SELECT 1 FROM viewer_registration_import WHERE token=? AND kind=? AND subject=?',
        (token, kind, subject)).fetchone()
    if not receipt:
        abort(404)
    removed = 0
    for entry in con.execute(
            'SELECT registrant_rowid,registered,email_digest,answers_digest '
            'FROM viewer_registration_import_entry WHERE token=?', (token,)):
        row = con.execute(
            'SELECT rowid,email_key,email,registered,answers FROM viewer_registrant '
            'WHERE rowid=? AND kind=? AND subject=? AND registered=?',
            (entry['registrant_rowid'], kind, subject, entry['registered'])).fetchone()
        if row is None:
            continue
        if (import_digest(row['email']) != entry['email_digest']
                or import_digest(row['answers']) != entry['answers_digest']):
            continue
        con.execute(
            'DELETE FROM viewer_registrant '
            'WHERE rowid=? AND kind=? AND subject=? AND registered=? AND email=? AND answers=?',
            (row['rowid'], kind, subject, row['registered'], row['email'], row['answers']))
        if kind == "showcase":
            permission = con.execute("""SELECT id FROM viewer_showcase_watch_permission
                WHERE showcase=? AND email_key=? AND registered=?""",
                                     (subject, row["email_key"], row["registered"])).fetchone()
            if permission:
                revoke_showcase_watch_permission(con, permission["id"])
        removed += 1
    con.execute('DELETE FROM viewer_registration_import_entry WHERE token=?', (token,))
    return dict(removed=removed)


def registrant_rows(con, kind, subject, limit=-1):
    return con.execute(
        """SELECT email,registered,answers FROM viewer_registrant WHERE kind=? AND subject=?
           ORDER BY registered DESC,email_key LIMIT ?""", (kind, subject, limit),
    )


def showcase_watch_permission(con, showcase, email_key, allowed):
    registered = con.execute("""SELECT registered FROM viewer_registrant
        WHERE kind='showcase' AND subject=? AND email_key=?""", (showcase, email_key)).fetchone()[0]
    prior = con.execute("SELECT id,registered FROM viewer_showcase_watch_permission WHERE showcase=? AND email_key=?",
                        (showcase, email_key)).fetchone()
    if prior and (not allowed or prior["registered"] != registered):
        revoke_showcase_watch_permission(con, prior["id"])
        prior = None
    if not allowed:
        return None
    if prior:
        return prior["id"]
    permission = uuid.uuid4().hex
    con.execute("INSERT INTO viewer_showcase_watch_permission VALUES(?,?,?,?)",
                (permission, showcase, email_key, registered))
    return permission


def add_showcase_watch_sample(con, showcase, permission, session):
    con.execute("""INSERT OR IGNORE INTO viewer_showcase_watch_sample(session,permission)
        SELECT v.id,p.id FROM viewer_showcase_watch_permission p
        JOIN viewer_registrant r ON r.kind='showcase' AND r.subject=p.showcase
           AND r.email_key=p.email_key AND r.registered=p.registered
        JOIN video_analytics_session v ON v.id=? AND v.played=1
        WHERE p.showcase=? AND p.id=?""", (session, showcase, permission))


def revoke_showcase_watch_permission(con, permission):
    con.execute("DELETE FROM viewer_showcase_watch_sample WHERE permission=?", (permission,))
    con.execute("DELETE FROM viewer_showcase_watch_permission WHERE id=?", (permission,))


def clear_showcase_watch_permissions(con, showcase):
    con.execute("""DELETE FROM viewer_showcase_watch_sample WHERE permission IN
        (SELECT id FROM viewer_showcase_watch_permission WHERE showcase=?)""", (showcase,))
    con.execute("DELETE FROM viewer_showcase_watch_permission WHERE showcase=?", (showcase,))


def showcase_watch_totals(con, showcase):
    return dict(con.execute("""SELECT r.email, sum(v.watched)/1000.0 FROM viewer_showcase_watch_permission p
        JOIN viewer_registrant r ON r.kind='showcase' AND r.subject=p.showcase
           AND r.email_key=p.email_key AND r.registered=p.registered
        JOIN viewer_showcase_watch_sample s ON s.permission=p.id
        JOIN video_analytics_session v ON v.id=s.session
        WHERE p.showcase=? GROUP BY r.email""", (showcase,)))


def csv_cell(value):
    if type(value) is bool:
        return "Yes" if value else "No"
    text = str(value)
    return "'" + text if text.lstrip().startswith(("=", "+", "-", "@")) or text[:1] in ("\t", "\r") else text


def save_preset(con, name, settings, *, replace=True):
    if not replace:
        row = con.execute("SELECT settings FROM viewer_form_preset WHERE name=?", (name,)).fetchone()
        if row and configured(safe_json.loads(row["settings"])) != settings:
            abort(409, "A registration preset already uses this name.")
    con.execute("""INSERT INTO viewer_form_preset VALUES(?,?) ON CONFLICT(name) DO UPDATE SET
                   settings=excluded.settings""", (name, json.dumps(settings)))


def vimeo_form_document(kind, source, duration):
    if not source:
        abort(404)
    request.max_content_length = 128 * 1024
    document = request.get_json()
    if (not isinstance(document, dict) or set(document) != {"version", "source", "form"}
            or type(document["version"]) is not int or document["version"] != 1):
        abort(422, "Choose a version 1 Vimeo form definition.")
    if document["source"] != source:
        abort(409, "This form definition belongs to a different Vimeo item.")
    form = document["form"]
    supported = {"email", "enabled", "heading", "description", "privacy_url", "layout",
                 "first_name", "last_name", "timing", "time_seconds", "fields", "translations"}
    if not isinstance(form, dict) or set(form) - supported:
        abort(422, "The definition contains unsupported form settings.")
    if form.get("email") != "required":
        abort(422, "Confirm that the source form required an email address.")
    questions = form.get("fields")
    if not isinstance(questions, list) or len(questions) > 20:
        abort(422, "List the source custom fields in order. Use an empty list only when there were none.")
    fields = []
    for index, question in enumerate(questions, 1):
        if not isinstance(question, dict):
            abort(422, f"Describe source field {index}.")
        field_type = question.get("type")
        extra = {"select": {"options"}, "checkbox": {"link"},
                 "hidden": {"parameter", "default_value"}}.get(
                     field_type, set()) if isinstance(field_type, str) else set()
        if field_type not in ("text", "select", "checkbox", "description", "hidden") or (
            set(question) - ({"id", "type", "label", "required"} | extra)
        ):
            abort(422, f"Source field {index} contains unsupported settings.")
        if field_type not in ("description", "hidden") and type(question.get("required")) is not bool:
            abort(422, f"Specify whether source field {index} was required.")
        if field_type in ("description", "hidden") and question.get("required", False) is not False:
            abort(422, f"Source field {index} is not an answerable question.")
        fields.append({"id": f"field_vimeo_{index}"} | question)

    source_enabled = form.get("enabled")
    if "enabled" in form and type(source_enabled) is not bool:
        abort(422, "Use true or false for the source registration setting, or omit it if unknown.")
    settings = configured({
        "first_name": "off", "last_name": "off",
        **{key: value for key, value in form.items() if key not in ("email", "enabled", "fields")},
        "fields": fields,
    })
    settings = validation(settings, kind)
    check_timing(settings, duration)
    return dict(settings=settings, source_enabled=source_enabled)


def vimeo_definition(kind, source, duration):
    payload = vimeo_form_document(kind, source, duration)
    response = make_response(payload)
    response.cache_control.private = True
    response.cache_control.no_store = True
    return response


def vimeo_account_form_preset_name(account):
    return f"Vimeo lead-capture form ({account.rsplit('/', 1)[-1]})"


def vimeo_account_form(con, account):
    row = con.execute(
        """SELECT account,revision,source_uri,settings,source_enabled,updated
           FROM vimeo_account_form WHERE account=?""",
        (account,),
    ).fetchone()
    if not row:
        return None
    settings = configured(safe_json.loads(row["settings"]))
    source_enabled = row["source_enabled"]
    return dict(account=row["account"], revision=row["revision"], source=row["source_uri"],
                settings=settings, source_enabled=None if source_enabled is None else bool(source_enabled),
                updated=row["updated"], imported=True, field_count=len(settings["fields"]),
                preset_name=vimeo_account_form_preset_name(account))


def save_vimeo_account_form(con, account, source_uri, settings, source_enabled):
    revision = uuid.uuid4().hex
    updated = time.time()
    con.execute(
        """INSERT INTO vimeo_account_form(account,revision,source_uri,settings,source_enabled,updated)
           VALUES(?,?,?,?,?,?)
           ON CONFLICT(account) DO UPDATE SET revision=excluded.revision, source_uri=excluded.source_uri,
               settings=excluded.settings, source_enabled=excluded.source_enabled, updated=excluded.updated""",
        (account, revision, source_uri, json.dumps(settings),
         None if source_enabled is None else int(source_enabled), updated),
    )
    save_preset(con, vimeo_account_form_preset_name(account), settings)
    return vimeo_account_form(con, account)


def check_timing(settings, duration):
    if (settings["timing"] == "during" and type(duration) in (int, float)
            and 0 < duration < float("inf") and settings["time_seconds"] >= duration):
        abort(422, "Choose a registration time before the end of the video.")


def operator_form(con, kind, uid, protected_public=False, *, duration=None, vimeo_source=None,
                  credential_owner):
    if request.method == "POST":
        return vimeo_definition(kind, vimeo_source, duration)
    revision, config = read_form(con, kind, uid)
    if request.method == "PUT":
        body = request.get_json()
        if not isinstance(body, dict) or body.get("revision") != revision:
            abort(409, "The registration form changed. Reopen the editor.")
        supplied = body.get("settings")
        if isinstance(supplied, dict) and "appearance" not in supplied:
            supplied = dict(supplied, appearance=config["appearance"])
        updated = validation(supplied, kind)
        check_timing(updated, duration)
        check_images(con, updated)
        if updated["enabled"] and protected_public:
            abort(409, "Registration cannot gate a designated public record.")
        name = text_field(body.get("preset_name", ""), "a registration preset name", 80)
        if name:
            owner = credential_owner(con)
            save_preset(con, name, updated)
            try:
                import unified_presets
                unified_presets.sync_from_legacy(con, owner)
            except sqlite3.OperationalError:
                pass
        if config != updated:
            if kind == "showcase" and (not updated["enabled"] or not updated["attendance_analytics"]):
                clear_showcase_watch_permissions(con, uid)
            if kind in ("video","showcase") and current_app.extensions.get("mailchimp_form_consent"):
                import library_mailchimp_forms
                library_mailchimp_forms.stop(con,kind,uid)
            if kind in ("video","showcase") and current_app.extensions.get("constant_contact_form_consent"):
                import library_list_registration
                library_list_registration.stop_all(con,kind,uid)
            revision = uuid.uuid4().hex
            config = updated
            con.execute("""INSERT INTO viewer_form VALUES(?,?,?,?) ON CONFLICT(kind,subject) DO UPDATE SET
                           revision=excluded.revision,settings=excluded.settings""", (kind, uid, revision, json.dumps(config)))
    watch = showcase_watch_totals(con, uid) if kind == "showcase" else {}
    presets = {}
    for row in con.execute("SELECT name,settings FROM viewer_form_preset ORDER BY name"):
        raw = safe_json.loads(row["settings"])
        if isinstance(raw, dict):
            presets[row["name"]] = configured(raw)
    return dict(revision=revision, settings=config, protected_public=protected_public, vimeo_source=vimeo_source,
                presets=presets,
                registrants=[dict(email=row["email"], registered=row["registered"], answers=json.loads(row["answers"]),
                                  **({"watch_seconds": watch.get(row["email"])} if kind == "showcase" else {}))
                             for row in registrant_rows(con, kind, uid, limit=100)])


def export(con, kind, uid):
    entries = [(row["email"], row["registered"], json.loads(row["answers"]))
               for row in registrant_rows(con, kind, uid)]
    keys = ["first_name", "last_name", *UTM_FIELDS]
    keys += sorted({key for _, _, values in entries for key in values if key.startswith("field_")})
    output = StringIO()
    csv_data = csv.writer(output)
    watch = showcase_watch_totals(con, uid) if kind == "showcase" else None
    csv_data.writerow(["email", "registration_date_utc", *keys, *(["watch_seconds"] if watch is not None else [])])
    for email, registered, answers in entries:
        row = [email, datetime.fromtimestamp(registered, timezone.utc).isoformat()]
        row += [answers.get(key, "") for key in keys]
        if watch is not None:
            row.append(watch.get(email, ""))
        csv_data.writerow(csv_cell(value) for value in row)
    return Response(output.getvalue(), mimetype="text/csv", headers={
        "Cache-Control": "no-store",
        "Content-Disposition": "attachment; filename=cueporch-registrants.csv",
    })


def register(app, tx, staff, credential_owner, get_work, protected_public):
    @app.context_processor
    def registration_language_names():
        return dict(registration_languages=registration_locale.LANGUAGES)

    @app.post("/api/registration/preview")
    def registration_preview():
        staff()
        request.max_content_length = 4 * 1024 * 1024
        body = request.get_json()
        if not isinstance(body, dict):
            abort(422, "Choose a registration preview.")
        screen = body.get("screen", "form")
        if screen not in ("form", "sign-on"):
            abort(422, "Choose a registration preview screen.")
        language = body.get("language", "en")
        if not isinstance(language, str) or language not in registration_locale.LANGUAGES:
            abort(422, "Choose a registration preview language.")
        settings = validation(body.get("settings"), "event" if body.get("event") is True else "video")
        with tx() as con:
            check_images(con, settings)
            form = presentation(con, settings, {"step": "email"} if screen == "sign-on" else None, language)
        response = make_response(dict(html=render_template(
            "registration_preview.html", registration=form, enrollment="",
            registration_preview=True, offer_attendee_sharing=form["attendance_analytics"],
        )))
        response.cache_control.private = True
        response.cache_control.no_store = True
        return response

    @app.route("/api/library/work/<uid>/registration", methods=["GET", "PUT", "POST"])
    def video_registration(uid):
        staff()
        with tx() as con:
            work = get_work(con, uid)
            if work.get("asset_type", "video") != "video":
                abort(404)
            vimeo_history = work.get("provider") == "vimeo"
            source_id = work.get("source_id")
            payload = operator_form(con, "video", uid, protected_public(con, uid),
                                    duration=work.get("duration_seconds"),
                                    vimeo_source=f"/videos/{source_id}" if vimeo_history and source_id else None,
                                    credential_owner=credential_owner)
            if request.method != "POST":
                payload["vimeo_history"] = vimeo_history
            return payload

    @app.post("/api/library/work/<uid>/registration/import")
    def import_video_registrants(uid):
        staff()
        with tx() as con:
            work = get_work(con, uid)
            if work.get("asset_type", "video") != "video":
                abort(404)
            response = make_response(import_registrants(con, "video", uid))
            response.headers["Cache-Control"] = "private, no-store"
            return response

    @app.get("/api/library/work/<uid>/registration/export")
    def export_registration(uid):
        staff()
        with tx() as con:
            get_work(con, uid)
            return export(con, "video", uid)

    @app.route("/api/library/work/<uid>/registration/vimeo-history", methods=["GET", "POST"])
    def vimeo_history(uid):
        staff()
        rows = None
        if request.method == "POST":
            request.max_content_length = registration_csv.MAX_BYTES + 128 * 1024
            rows = vimeo_registration_history.read(request.files.get("registrants"))
        with tx() as con:
            work = get_work(con, uid)
            if work.get("provider") != "vimeo":
                abort(404)
            if work.get("asset_type", "video") != "video":
                abort(404)
            if rows is not None:
                dedup = {}
                for row in rows:
                    dedup[vimeo_registration_history.row_key(row)] = row
                con.executemany(
                    "INSERT INTO vimeo_registration_history(work,row_key,row_json) VALUES(?,?,?) "
                    "ON CONFLICT(work,row_key) DO UPDATE SET row_json=excluded.row_json",
                    [(uid, key, json.dumps(row, separators=(",", ":"), ensure_ascii=False))
                     for key, row in dedup.items()],
                )
                archive = con.execute(
                    "SELECT COUNT(*) FROM vimeo_registration_history WHERE work=?", (uid,)
                ).fetchone()[0]
                return dict(imported=len(dedup), archive=archive)
            result = con.execute(
                "SELECT row_json FROM vimeo_registration_history WHERE work=? ORDER BY row_key",
                (uid,),
            ).fetchall()
            columns = list(vimeo_registration_history.COLUMNS)
            buf = StringIO()
            writer = csv.writer(buf)
            writer.writerow(columns)
            for (raw,) in result:
                row = json.loads(raw)
                writer.writerow([csv_cell(row.get(column, "")) for column in columns])
            response = Response(buf.getvalue(), mimetype="text/csv")
            response.headers["Content-Disposition"] = 'attachment; filename="vimeo-registration-history.csv"'
            response.headers["Cache-Control"] = "private, no-store"
            return response
