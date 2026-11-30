"""Apply a single portable preset to an existing workspace."""

import base64
import binascii
import hashlib
import json
import re

from flask import abort, request

from browser_account_security import json_mutation, private, same_origin, secure_site
import library_appearance
import library_privacy
import library_registration
import review_settings
from team_brand_kits import FONT_BYTES, validate_font


APPEARANCE = "video_appearance_preset"
ASSETS = {
    "logo": ("review_logo", 4 * 1024**2),
    "custom_font": ("team_brand_font", FONT_BYTES),
}
PRESET_BYTES = 8 * 1024**2 + 16384
DIGEST = re.compile(r"[0-9a-f]{64}")


def assets_for(settings):
    for field, (table, limit) in ASSETS.items():
        digest = settings.get(field)
        if digest is None:
            continue
        if not isinstance(digest, str) or not DIGEST.fullmatch(digest):
            abort(400, "Choose valid appearance asset checksums.")
        yield field, table, limit, digest


def restore_appearance_assets(con, settings, package):
    assets = package.get("assets")
    if type(package.get("version")) is not int or package["version"] != 1 or not isinstance(assets, dict):
        abort(400, "Choose a CuePorch appearance preset file.")
    entries = list(assets_for(settings))
    if assets.keys() != {field for field, _, _, _ in entries}:
        abort(400, "The preset file must include its referenced logo and font.")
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
        if field == "logo":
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


def import_defaults(con, actor, kind, record, settings, body, replace, enforce_sharing):
    review = kind == "review_defaults"
    exists = (con.execute("SELECT 1 FROM review_defaults WHERE id=1").fetchone() if review else
              con.execute("SELECT 1 FROM library_upload_defaults WHERE actor=?", (actor,)).fetchone())
    if exists and not replace:
        abort(409, "Defaults are already saved here. Approve replacing them before importing.")

    requires_password = record.get("requires_new_password")
    if type(requires_password) is not bool:
        abort(400, "Include the preset's password requirement.")
    password = body.get("password")
    if (requires_password or (not review and settings.get("visibility") == "password")) and not password:
        abort(400, "Enter a new password to import this protected preset.")
    if "password" in body:
        settings = settings | {"password": password}

    if review:
        review_settings.save_defaults(con, settings)
    else:
        library_privacy.save_upload_defaults(con, actor, settings, enforce_sharing)


def appearance_settings(con, record, replace, package=None):
    surface, settings = record.get("surface"), record.get("settings")
    if surface not in library_appearance.SURFACES or not isinstance(settings, dict):
        abort(400, "Choose a watch or embed appearance preset.")
    if package is not None:
        restore_appearance_assets(con, settings, package)
    values = library_appearance.validate(con, settings, surface)
    library_appearance.save_preset(con, surface, record.get("name"), values, replace=replace)


def register(app, tx, staff, credential_owner, origin, enforce_sharing):
    @app.get("/api/team/presets/appearance")
    def export_appearance_preset():
        credential_owner()
        same_origin(secure_site(origin))
        surface, name = request.args.get("surface"), request.args.get("name")
        if surface is None and name is None:
            return private("", 204)
        with tx() as con:
            row = con.execute("""SELECT name,settings FROM video_appearance_preset
                              WHERE surface=? AND name=?""", (surface, name)).fetchone()
            if row is None:
                abort(404, "Choose a saved appearance preset to export.")
            settings = json.loads(row["settings"])
            assets = {}
            for field, table, limit, digest in assets_for(settings):
                asset = con.execute(f"SELECT mime,content FROM {table} WHERE digest=?", (digest,)).fetchone()
                if asset is None or len(asset["content"]) > limit or hashlib.sha256(asset["content"]).hexdigest() != digest:
                    abort(409, "The stored preset asset could not be verified.")
                assets[field] = dict(sha256=digest, mime=asset["mime"],
                                     data=base64.b64encode(asset["content"]).decode("ascii"))
        return private(dict(version=1, kind=APPEARANCE, assets=assets,
                            record=dict(surface=surface, name=row["name"], settings=settings)))

    @app.post("/api/team/presets/appearance")
    def import_appearance_preset():
        credential_owner()
        request.max_content_length = PRESET_BYTES
        body = json_mutation(secure_site(origin), "X-CuePorch-Team")
        record, replace = body.get("record"), body.get("replace", False)
        if body.get("kind") != APPEARANCE or not isinstance(record, dict) or type(replace) is not bool:
            abort(400, "Choose a CuePorch appearance preset file.")
        with tx() as con:
            appearance_settings(con, record, replace, package=body)
            surface = record["surface"]
            name = con.execute("SELECT name FROM video_appearance_preset WHERE surface=? AND name=?",
                               (surface, record["name"].strip())).fetchone()["name"]
        return private(dict(surface=surface, name=name))

    @app.post("/api/team/presets/import")
    def import_preset():
        actor = staff()
        body = json_mutation(secure_site(origin), "X-CuePorch-Team")
        kind, record, replace = body.get("kind"), body.get("record"), body.get("replace", False)
        if kind != "library_upload_defaults":
            credential_owner()
        if not isinstance(record, dict) or not isinstance(record.get("settings"), dict) or type(replace) is not bool:
            abort(400, "Choose a portable preset record and whether to replace existing settings.")
        # A portable settings object never supplies a password or password hash.
        settings = {key: value for key, value in record["settings"].items() if key not in ("password", "password_hash")}
        with tx() as con:
            if kind == APPEARANCE:
                appearance_settings(con, record | {"settings": settings}, replace)
            elif kind == "viewer_form_preset":
                name = library_registration.text_field(record.get("name"), "a registration preset name", 80, True)
                source = "event" if settings.get("attendance_analytics") else "video"
                values = library_registration.validation(library_registration.DEFAULT | settings, source)
                library_registration.check_images(con, values)
                library_registration.save_preset(con, name, values, replace=replace)
            elif kind in ("review_defaults", "library_upload_defaults"):
                import_defaults(con, actor, kind, record, settings, body, replace, enforce_sharing)
            else:
                abort(400, "Choose an appearance, registration, review or upload preset.")
        return private({"imported": kind})
