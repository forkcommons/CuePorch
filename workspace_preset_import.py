"""Apply a single portable preset to an existing workspace."""

from flask import abort

from browser_account_security import json_mutation, private, secure_site
import library_appearance
import library_privacy
import library_registration
import review_settings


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


def register(app, tx, staff, credential_owner, origin, enforce_sharing):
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
            if kind == "video_appearance_preset":
                surface = record.get("surface")
                if surface not in library_appearance.SURFACES:
                    abort(400, "Choose a watch or embed appearance preset.")
                values = library_appearance.validate(con, settings, surface)
                library_appearance.save_preset(con, surface, record.get("name"), values, replace=replace)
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
