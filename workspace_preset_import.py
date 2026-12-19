"""Apply a single portable preset to an existing workspace."""

import base64
import binascii
import hashlib
import re
import sqlite3

from flask import abort, render_template, request
from werkzeug.exceptions import Forbidden

from browser_account_security import json_mutation, private, same_origin, secure_site
import library_appearance
import library_privacy
import library_registration
import library_upload_metadata
import review_settings
import safe_json
from team_brand_kits import FONT_BYTES, validate_font


APPEARANCE = "video_appearance_preset"
REGISTRATION = "viewer_form_preset"
REVIEW = "review_defaults"
UPLOAD = "library_upload_defaults"
APPEARANCE_ASSETS = {
    "logo": ("review_logo", 4 * 1024**2),
    "custom_font": ("team_brand_font", FONT_BYTES),
}
ASSETS_BY_KIND = {
    APPEARANCE: APPEARANCE_ASSETS,
    REGISTRATION: {"logo": APPEARANCE_ASSETS["logo"], "background_image": APPEARANCE_ASSETS["logo"]},
    REVIEW: {"logo": APPEARANCE_ASSETS["logo"]},
}
PRESET_BYTES = 8 * 1024**2 + 16384
TRANSFER_BYTES = 12 * 1024**2 + 16384
DIGEST = re.compile(r"[0-9a-f]{64}")


def assets_for(settings, kind):
    if kind == REGISTRATION:
        settings = settings.get("appearance", {})
        if not isinstance(settings, dict):
            abort(400, "Choose valid registration appearance settings.")
    for field, (table, limit) in ASSETS_BY_KIND.get(kind, {}).items():
        digest = settings.get(field)
        if digest is None:
            continue
        if not isinstance(digest, str) or not DIGEST.fullmatch(digest):
            abort(400, "Choose valid appearance asset checksums.")
        yield field, table, limit, digest


def restore_assets(con, kind, settings, package):
    assets = package.get("assets")
    if type(package.get("version")) is not int or package["version"] != 1 or not isinstance(assets, dict):
        abort(400, "Choose a CuePorch preset file.")
    entries = list(assets_for(settings, kind))
    if assets.keys() != {field for field, _, _, _ in entries}:
        abort(400, "The preset file must include its referenced artwork and font.")
    for field, table, limit, digest in entries:
        entry = assets[field]
        if not isinstance(entry, dict) or not isinstance(entry.get("data"), str) or entry.get("sha256") != digest:
            abort(400, "The preset asset does not match its checksum.")
        if len(entry["data"]) > 4 * ((limit + 2) // 3):
            abort(413, "An appearance asset is too large.")
        try:
            content = base64.b64decode(entry["data"], validate=True)
        except (ValueError, binascii.Error):
            abort(400, "The preset file contains unreadable asset data.")
        if len(content) > limit:
            abort(413, "An appearance asset is too large.")
        if hashlib.sha256(content).hexdigest() != digest:
            abort(400, "The preset asset does not match its checksum.")
        mime = entry.get("mime")
        if table == "review_logo":
            detected = review_settings.logo_mime(content)
        else:
            extension = ".ttf" if mime == "font/ttf" else ".otf" if mime == "font/otf" else ""
            detected = validate_font(content, extension)
        if mime != detected:
            abort(415, "The preset asset type does not match its contents.")
        con.execute(f"INSERT OR IGNORE INTO {table} VALUES (?,?,?)", (digest, mime, content))
        stored = con.execute(f"SELECT mime,content FROM {table} WHERE digest=?", (digest,)).fetchone()
        if (stored["mime"], stored["content"]) != (mime, content):
            abort(422, "A local appearance asset does not match its checksum.")


def package_for(con, kind, record):
    assets = {}
    for field, table, limit, digest in assets_for(record["settings"], kind):
        asset = con.execute(f"SELECT mime,content FROM {table} WHERE digest=?", (digest,)).fetchone()
        if asset is None or len(asset["content"]) > limit or hashlib.sha256(asset["content"]).hexdigest() != digest:
            abort(409, "The stored preset asset could not be verified.")
        assets[field] = dict(sha256=digest, mime=asset["mime"],
                             data=base64.b64encode(asset["content"]).decode("ascii"))
    return dict(version=1, kind=kind, assets=assets, record=record)


def default_record(con, kind, actor):
    if kind == REVIEW:
        return con.execute("SELECT settings,password_hash IS NOT NULL AS requires_new_password FROM review_defaults").fetchone()
    return con.execute("""SELECT settings,password_hash IS NOT NULL AS requires_new_password
                          FROM library_upload_defaults WHERE actor=?""", (actor,)).fetchone()


def import_defaults(con, actor, kind, record, settings, body, replace, enforce_sharing):
    review = kind == REVIEW
    exists = default_record(con, kind, actor)
    if exists and not replace:
        abort(409, "Defaults are already saved here. Approve replacing them before importing.")

    requires_password = record.get("requires_new_password")
    if type(requires_password) is not bool:
        abort(400, "Include the preset's password requirement.")
    password, remove_password = review_settings.requested_password(body)
    protected = requires_password or (
        not review and settings.get("visibility") == "password"
    )
    if protected and password is None:
        abort(400, "Enter a new password to import this protected preset.")
    payload = dict(settings)
    if password is not None:
        payload["password"] = password

    if review:
        if remove_password:
            payload["remove_password"] = True
        review_settings.save_defaults(con, payload)
    else:
        library_privacy.save_upload_defaults(con, actor, payload, enforce_sharing)


def appearance_settings(con, record, replace, package=None):
    surface, settings = record.get("surface"), record.get("settings")
    if surface not in library_appearance.SURFACES or not isinstance(settings, dict):
        abort(400, "Choose a watch or embed appearance preset.")
    if package is not None:
        restore_assets(con, APPEARANCE, settings, package)
    values = library_appearance.validate(con, settings, surface)
    library_appearance.save_preset(con, surface, record.get("name"), values, replace=replace)


def register(app, tx, staff, credential_owner, origin, enforce_sharing):
    @app.get("/operator/presets")
    def preset_transfer_page():
        return private(render_template("workspace_preset_transfer.html", team=request.args.get("team") == "1"))

    @app.get("/api/team/presets")
    def list_presets():
        same_origin(secure_site(origin))
        with tx(write=False) as con:
            actor = staff(con, touch=False)
            try:
                credential_owner(con, touch=False)
                owner = True
            except Forbidden:
                owner = False
            entries = []
            if owner:
                entries.extend(dict(row, kind=APPEARANCE) for row in con.execute(
                    "SELECT surface,name FROM video_appearance_preset ORDER BY surface,name"))
                entries.extend(dict(row, kind=REGISTRATION) for row in con.execute(
                    "SELECT name FROM viewer_form_preset ORDER BY name"))
                if default_record(con, REVIEW, actor):
                    entries.append(dict(kind=REVIEW))
            if default_record(con, UPLOAD, actor):
                entries.append(dict(kind=UPLOAD))
        return private(dict(entries=entries, import_kinds=[APPEARANCE, REGISTRATION, REVIEW, UPLOAD] if owner else [UPLOAD]))

    @app.get("/api/team/presets/export")
    def export_preset():
        same_origin(secure_site(origin))
        kind, name, surface = (request.args.get(field) for field in ("kind", "name", "surface"))
        with tx(write=False) as con:
            actor = staff(con, touch=False)
            if kind != UPLOAD:
                credential_owner(con, touch=False)
            if kind == APPEARANCE:
                row = con.execute("SELECT name,surface,settings FROM video_appearance_preset WHERE surface=? AND name=?",
                                  (surface, name)).fetchone()
            elif kind == REGISTRATION:
                row = con.execute("SELECT name,settings FROM viewer_form_preset WHERE name=?", (name,)).fetchone()
            elif kind in (REVIEW, UPLOAD):
                row = default_record(con, kind, actor)
            else:
                abort(400, "Choose an appearance, registration, review or upload preset.")
            if row is None:
                abort(404, "Choose a saved preset.")
            raw = safe_json.loads(row["settings"])
            record = dict(row, settings=raw if isinstance(raw, dict) else {})
            if "requires_new_password" in record:
                record["requires_new_password"] = bool(record["requires_new_password"])
            return private(package_for(con, kind, record))

    @app.get("/api/team/presets/appearance")
    def export_appearance_preset():
        same_origin(secure_site(origin))
        surface, name = request.args.get("surface"), request.args.get("name")
        with tx(write=False) as con:
            credential_owner(con, touch=False)
            if surface is None and name is None:
                return private("", 204)
            row = con.execute("""SELECT name,settings FROM video_appearance_preset
                              WHERE surface=? AND name=?""", (surface, name)).fetchone()
            if row is None:
                abort(404, "Choose a saved appearance preset to export.")
            raw = safe_json.loads(row["settings"])
            return private(package_for(con, APPEARANCE, dict(surface=surface, name=row["name"],
                                                            settings=raw if isinstance(raw, dict) else {})))

    @app.post("/api/team/presets/appearance")
    def import_appearance_preset():
        actor = credential_owner()
        request.max_content_length = PRESET_BYTES
        body = json_mutation(secure_site(origin), "X-CuePorch-Team")
        record, replace = body.get("record"), body.get("replace", False)
        if (body.get("kind") != APPEARANCE or not isinstance(record, dict) or type(replace) is not bool
                or not safe_json.within_depth(record.get("settings"))):
            abort(400, "Choose a CuePorch appearance preset file.")
        with tx() as con:
            appearance_settings(con, record, replace, package=body)
            try:
                import unified_presets
                unified_presets.sync_from_legacy(con, actor)
            except sqlite3.OperationalError:
                pass
            surface = record["surface"]
            name = con.execute("SELECT name FROM video_appearance_preset WHERE surface=? AND name=?",
                               (surface, record["name"].strip())).fetchone()["name"]
        return private(dict(surface=surface, name=name))

    @app.post("/api/team/presets/import")
    def import_preset():
        actor = staff()
        request.max_content_length = TRANSFER_BYTES
        body = json_mutation(secure_site(origin), "X-CuePorch-Team")
        kind, record, replace = body.get("kind"), body.get("record"), body.get("replace", False)
        if kind != UPLOAD:
            credential_owner()
        if (not isinstance(record, dict) or not isinstance(record.get("settings"), dict)
                or type(replace) is not bool or not safe_json.within_depth(record.get("settings"))):
            abort(400, "Choose a portable preset record and whether to replace existing settings.")
        # A portable settings object never supplies a password or password hash.
        settings = {key: value for key, value in record["settings"].items() if key not in ("password", "password_hash")}
        package = body if "version" in body or "assets" in body else None
        with tx() as con:
            if kind == APPEARANCE:
                appearance_settings(con, record | {"settings": settings}, replace, package=package)
            elif kind == REGISTRATION:
                name = library_registration.text_field(record.get("name"), "a registration preset name", 80, True)
                values = library_registration.validate_preset(settings)
                if package is not None:
                    restore_assets(con, kind, values, package)
                library_registration.check_images(con, values)
                library_registration.save_preset(con, name, values, replace=replace)
            elif kind in (REVIEW, UPLOAD):
                if package is not None:
                    restore_assets(con, kind, settings, package)
                    if kind == REVIEW:
                        settings = review_settings.DEFAULTS | settings
                    else:
                        settings.setdefault(library_upload_metadata.FIELD, {})
                if (record.get("requires_new_password") is False
                        and settings.get("visibility") != "password"):
                    supplied, _ = review_settings.requested_password(body)
                    if supplied is None:
                        body = {
                            key: value for key, value in body.items() if key != "password"
                        } | {"remove_password": True}
                import_defaults(con, actor, kind, record, settings, body, replace, enforce_sharing)
            else:
                abort(400, "Choose an appearance, registration, review or upload preset.")
            try:
                import unified_presets
                unified_presets.sync_from_legacy(con, actor)
            except sqlite3.OperationalError:
                pass
        return private({"imported": kind})
