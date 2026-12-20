"""Workspace identity displayed on team, creator and public catalog pages."""

import hashlib
import re
import uuid
from io import BytesIO

from flask import Response, abort, render_template, request, url_for
from PIL import Image, ImageOps

from library_interactivity import web_link
from browser_account_security import private, same_origin, secure_site


SCHEMA = """
CREATE TABLE IF NOT EXISTS workspace_policy_link(
 kind TEXT PRIMARY KEY, address TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS team_branding(
 id INTEGER PRIMARY KEY CHECK(id=1), label TEXT NOT NULL, accent TEXT NOT NULL,
 logo TEXT REFERENCES review_logo(digest), revision TEXT NOT NULL);
"""
ACCENT = re.compile(r"#[0-9a-f]{6}")
LOGO_BYTES = 5_000_000
DEFAULT_ACCENT = "#005b50"
TYPES = {"PNG": "image/png", "JPEG": "image/jpeg"}
POLICY_LABELS = {
    "terms": "Terms of use",
    "privacy": "Privacy policy",
    "privacy_choices": "Your Privacy Choices",
    "us_state_privacy": "U.S. State Privacy",
    "copyright": "Copyright",
    "cookies": "Cookies",
}


def policy_links(con):
    return dict(con.execute("SELECT kind,address FROM workspace_policy_link"))


def read(con, institution):
    row = con.execute("SELECT label,accent,logo,revision FROM team_branding WHERE id=1").fetchone()
    if not row:
        return dict(label=institution, accent=DEFAULT_ACCENT, logo=None, revision="", policy_links={})
    settings = dict(row)
    if settings["logo"]:
        settings["logo"] = url_for("workspace_logo", digest=settings["logo"])
    settings["policy_links"] = policy_links(con)
    return settings


def identity_fields(name, accent):
    if not isinstance(name, str) or not 1 <= len(name.strip()) <= 32:
        abort(400, "Enter a workspace name of 1 to 32 characters.")
    if not isinstance(accent, str) or not ACCENT.fullmatch(accent.lower()):
        abort(400, "Choose a six-digit accent color.")
    return name.strip(), accent.lower()


def logo_bytes(upload):
    content = upload.read(LOGO_BYTES + 1)
    if len(content) > LOGO_BYTES:
        abort(413, f"Use a JPEG or PNG image up to {LOGO_BYTES // 1_000_000} MB.")
    try:
        with Image.open(BytesIO(content), formats=("PNG", "JPEG")) as image:
            mime = TYPES[image.format]
            if image.width * image.height > 25_000_000:
                abort(413, "Use a logo smaller than 25 million pixels.")
            oriented = ImageOps.exif_transpose(image)
            oriented.thumbnail((1024, 1024))
            normalized = Image.new("RGBA" if image.format == "PNG" else "RGB", oriented.size)
            normalized.paste(oriented.convert(normalized.mode))
            target = BytesIO()
            normalized.save(target, format=image.format)
    except (OSError, ValueError, Image.DecompressionBombError):
        abort(415, "Choose a readable JPEG or PNG image.")
    return mime, target.getvalue()


def save_identity(con, label, accent, image, logo=None):
    if image:
        mime, content = image
        logo = hashlib.sha256(content).hexdigest()
        con.execute("INSERT OR IGNORE INTO review_logo VALUES(?,?,?)", (logo, mime, content))
    con.execute("""INSERT INTO team_branding VALUES(1,?,?,?,?) ON CONFLICT(id) DO UPDATE SET
        label=excluded.label,accent=excluded.accent,logo=excluded.logo,revision=excluded.revision""",
        (label, accent, logo, uuid.uuid4().hex))


def register(app, tx, staff, institution, origin):
    app.add_template_global(POLICY_LABELS, "workspace_policy_labels")

    @app.template_global()
    def workspace_policy_links():
        with tx(write=False) as con:
            return policy_links(con)

    @app.template_global()
    def workspace_brand_info():
        with tx(write=False) as con:
            return read(con, institution)

    @app.get("/team/settings")
    def workspace_settings_page():
        secure_site(origin)
        return private(render_template("team_settings.html", logo_mb=LOGO_BYTES // 1_000_000))

    @app.get("/team/brand/<digest>")
    def workspace_logo(digest):
        with tx() as con:
            logo = con.execute("""SELECT image.mime,image.content FROM team_branding b
                JOIN review_logo image ON image.digest=b.logo WHERE b.id=1 AND b.logo=?""", (digest,)).fetchone()
        if logo is None:
            abort(404)
        response = Response(logo["content"], mimetype=logo["mime"])
        response.cache_control.no_store = True
        response.headers["X-Content-Type-Options"] = "nosniff"
        return response

    @app.route("/api/team/settings", methods=("GET", "PUT"))
    def workspace_settings():
        staff()
        if request.method in ("GET", "HEAD"):
            with tx() as con:
                return private(read(con, institution))
        secure = secure_site(origin)
        same_origin(secure)
        if request.headers.get("X-CuePorch-Team") != "1" or request.mimetype != "multipart/form-data":
            abort(403)
        request.max_content_length = LOGO_BYTES + 65_536
        label, accent = identity_fields(request.form.get("name"), request.form.get("accent"))
        upload = request.files.get("logo")
        image = logo_bytes(upload) if upload else None
        with tx() as con:
            current = con.execute("SELECT logo,revision FROM team_branding WHERE id=1").fetchone()
            if request.form.get("revision") != (current["revision"] if current else ""):
                abort(409, "Workspace branding changed. Reload settings before saving.")
            for field in POLICY_LABELS:
                if field in request.form:
                    address = web_link(request.form[field])
                    if address:
                        con.execute("INSERT INTO workspace_policy_link VALUES(?,?) ON CONFLICT(kind) DO UPDATE SET address=excluded.address", (field,address))
                    else:
                        con.execute("DELETE FROM workspace_policy_link WHERE kind=?", (field,))
            logo = current["logo"] if current and request.form.get("remove_logo") != "yes" else None
            save_identity(con, label, accent, image, logo)
            return private(read(con, institution))

    def workspace_brand():
        with tx() as con:
            return read(con, institution)

    return workspace_brand
