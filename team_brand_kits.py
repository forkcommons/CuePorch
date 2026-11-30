"""Versioned reusable branding and archived video bookends."""

import hashlib
import json
import re
import uuid
from io import BytesIO
from struct import unpack_from

from flask import Response, abort, render_template, request
from PIL import Image, ImageFont

from browser_account_security import private, same_origin, secure_site
from catalog import video_version_key
from library_appearance import COLORS, brand_image, imported_settings, stored_image_blob, validate

SCHEMA = """
CREATE TABLE IF NOT EXISTS team_brand_kit(
 id TEXT PRIMARY KEY, name TEXT COLLATE NOCASE UNIQUE, revision TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS team_brand_kit_revision(
 revision TEXT PRIMARY KEY, kit TEXT NOT NULL, settings TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS team_brand_font(
 digest TEXT PRIMARY KEY, mime TEXT NOT NULL, content BLOB NOT NULL);
"""
VISUAL_FIELDS = [name for name, _ in COLORS] + ["font", "logo"]
FONT_BYTES = 2 * 1024 * 1024
FONT_FORMATS = {".ttf": (b"\x00\x01\x00\x00", "font/ttf"), ".otf": (b"OTTO", "font/otf")}
DIGEST = re.compile(r"[0-9a-f]{64}")


def font_blob(con, digest):
    if not isinstance(digest, str) or not DIGEST.fullmatch(digest):
        return None
    return con.execute("SELECT mime,content FROM team_brand_font WHERE digest=?", (digest,)).fetchone()


def upload_font(upload):
    content = upload.read(FONT_BYTES + 1)
    if len(content) > FONT_BYTES:
        abort(413, "Choose a font up to 2 MiB.")
    extension = "." + upload.filename.rsplit(".", 1)[-1].lower()
    signature, mime = FONT_FORMATS.get(extension, (None, None))
    if len(content) < 12 or signature != content[:4]:
        abort(415, "Choose a TrueType (.ttf) or OpenType (.otf) font.")
    tables = unpack_from(">H", content, 4)[0]
    directory_end = 12 + 16 * tables
    if not tables or directory_end > len(content):
        abort(415, "Choose a readable font.")
    for position in range(12, directory_end, 16):
        offset, length = unpack_from(">II", content, position + 8)
        if offset < directory_end or offset + length > len(content):
            abort(415, "Choose a readable font.")
    try:
        font = ImageFont.truetype(BytesIO(content), 32)
        font.getmask("CuePorch")
    except (OSError, ValueError, OverflowError):
        abort(415, "Choose a readable font.")
    return mime, content


def written_kit(con, kit_id, revision):
    row = con.execute("SELECT settings FROM team_brand_kit_revision WHERE kit=? AND revision=?",
                      (kit_id, revision)).fetchone()
    if row is None:
        abort(409, "This version of the brand kit is unavailable. Choose another kit.")
    return json.loads(row[0])


def current_kits(con):
    rows = con.execute("""SELECT r.settings FROM team_brand_kit k
          JOIN team_brand_kit_revision r ON r.revision=k.revision ORDER BY k.name""")
    return [json.loads(row[0]) for row in rows]


def write_kit(con, kit):
    kit_id, name, revision = (kit[key] for key in ("id", "name", "revision"))
    con.execute("INSERT INTO team_brand_kit_revision VALUES (?,?,?)", (revision, kit_id, json.dumps(kit)))
    con.execute("""INSERT INTO team_brand_kit VALUES(?,?,?) ON CONFLICT(id) DO UPDATE SET
                name=excluded.name,revision=excluded.revision""", (kit_id, name, revision))
    return kit


def import_vimeo_logos(con, root, works):
    # The original revision remains after edits or removal, preserving that decision on repeat transfers.
    imported = {row[0] for row in con.execute("""
        SELECT json_extract(settings, '$.vimeo_logo') FROM team_brand_kit_revision
        WHERE json_type(settings, '$.vimeo_logo') = 'text'
    """)}
    for work in works:
        style = imported_settings(work, "embed")
        digest = style.get("logo") if style else None
        if not digest or digest in imported:
            continue
        asset = stored_image_blob(root, work.get("source_embed_logo"), digest)
        if asset is None:
            continue
        mime, content = asset
        try:
            with Image.open(BytesIO(content), formats=("PNG", "JPEG", "WEBP")) as image:
                if image.width * image.height > 25_000_000:
                    continue
                image.load()
        except (OSError, ValueError, SyntaxError, Image.DecompressionBombError):
            continue
        title = "".join(char for char in work["title"] if char.isprintable()).strip()
        prefix = f"Vimeo logo - {title}" if title else "Vimeo logo"
        name = prefix[:80].rstrip()
        number = 2
        while con.execute("SELECT 1 FROM team_brand_kit WHERE name=?", (name,)).fetchone():
            suffix = f" ({number})"
            name = prefix[:80 - len(suffix)].rstrip() + suffix
            number += 1
        con.execute("INSERT OR IGNORE INTO review_logo VALUES (?,?,?)", (digest, mime, content))
        write_kit(con, dict(id=uuid.uuid4().hex, revision=uuid.uuid4().hex, name=name,
                            style={field: style[field] for field in VISUAL_FIELDS},
                            intro=None, outro=None, vimeo_logo=digest))
        imported.add(digest)


def register(app, tx, staff, origin, root, get_work, video_source):
    @app.get("/operator/brand-kits")
    def brand_kits_page():
        secure_site(origin)
        return private(render_template("brand_kits.html", colors=COLORS, team=request.args.get("team") == "1"))

    def check_mutation():
        secure = secure_site(origin)
        same_origin(secure)
        upload = None
        if request.method != "DELETE" and request.mimetype == "multipart/form-data":
            request.max_content_length = FONT_BYTES + 65_536
            try:
                body = json.loads(request.form.get("settings", ""))
            except ValueError:
                abort(400, "Enter brand kit settings.")
            upload = request.files.get("font")
            upload = upload_font(upload) if upload and upload.filename else None
        else:
            body = request.get_json()
        if not isinstance(body, dict):
            abort(400, "Enter brand kit settings.")
        return body, upload

    def clip(con, raw, previous):
        if raw is None:
            return None
        if not isinstance(raw, str):
            abort(400, "Choose an archived video for the intro or outro.")
        selected = get_work(con, raw)
        if selected.get("asset_type", "video") != "video":
            abort(400, "Choose an archived video for the intro or outro.")
        if previous and previous["work"] == raw:
            return previous
        _, info = video_source(root, selected)
        end = round(info["duration"] * 1000)
        if end < 100:
            abort(422, "Choose a clip at least 0.1 seconds long.")
        return dict(work=raw, cut=video_version_key(selected), start=0, end=end)

    def save(con, kit_id, body, upload, previous=None):
        name = body.get("name")
        if not isinstance(name, str) or not 1 <= len(name.strip()) <= 80:
            abort(400, "Enter a brand kit name of up to 80 characters.")
        name = name.strip()
        if con.execute("SELECT 1 FROM team_brand_kit WHERE name=? AND id<>?", (name, kit_id)).fetchone():
            abort(409, "That brand kit name is already in use.")
        style = validate(con, body.get("style"), "watch")
        revision = uuid.uuid4().hex
        previous = previous or {}
        previous_font = previous.get("style", {}).get("custom_font")
        selected_font = body["style"].get("custom_font", previous_font)
        if selected_font is not None and selected_font != previous_font:
            abort(400, "Upload a font with this brand kit.")
        if upload:
            mime, content = upload
            selected_font = hashlib.sha256(content).hexdigest()
            con.execute("INSERT OR IGNORE INTO team_brand_font VALUES (?,?,?)", (selected_font, mime, content))
        visual = {field: style[field] for field in VISUAL_FIELDS}
        if selected_font:
            visual["custom_font"] = selected_font
        kit = dict(id=kit_id, revision=revision, name=name, style=visual,
                   intro=clip(con, body.get("intro"), previous.get("intro")),
                   outro=clip(con, body.get("outro"), previous.get("outro")))
        return write_kit(con, kit)

    @app.route("/api/library/brand-kits", methods=["GET", "POST"])
    def brand_kits_api():
        staff()
        if request.method == "POST":
            body, upload = check_mutation()
            with tx() as con:
                return private(save(con, uuid.uuid4().hex, body, upload), 201)
        with tx() as con:
            kits = current_kits(con)
            brand = con.execute("SELECT logo FROM team_branding WHERE id=1").fetchone()
            workspace_logo = brand[0] if brand else None
            digests = {kit["style"]["logo"] for kit in kits} | {workspace_logo}
            images = {digest: brand_image(con, digest) for digest in digests if digest}
            return private(dict(kits=kits, logos=images, workspace_logo=workspace_logo))

    @app.route("/api/library/brand-kits/<kit_id>", methods=["PUT", "DELETE"])
    def brand_kit_api(kit_id):
        staff()
        body, upload = check_mutation()
        with tx() as con:
            row = con.execute("SELECT revision FROM team_brand_kit WHERE id=?", (kit_id,)).fetchone()
            if row is None:
                abort(404, "This brand kit has been removed.")
            if body.get("revision") != row["revision"]:
                abort(409, "The brand kit changed. Open it again before editing.")
            if request.method == "DELETE":
                con.execute("DELETE FROM team_brand_kit WHERE id=?", (kit_id,))
                return private("", 204)
            return private(save(con, kit_id, body, upload, written_kit(con, kit_id, row["revision"])))

    @app.get("/api/library/brand-kits/font/<digest>")
    def brand_kit_font(digest):
        staff()
        with tx() as con:
            font = font_blob(con, digest)
        if font is None:
            abort(404)
        response = private(Response(font["content"], mimetype=font["mime"]))
        response.headers["X-Content-Type-Options"] = "nosniff"
        return response
