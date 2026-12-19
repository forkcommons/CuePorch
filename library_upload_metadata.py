"""Metadata inherited at ingest by new direct Library videos."""

import json
import sqlite3

from flask import abort

import content_rating
import subtitles
import safe_json


SCHEMA = """
CREATE TABLE IF NOT EXISTS library_folder_upload_metadata(
 folder TEXT PRIMARY KEY, settings TEXT NOT NULL);
"""
DETAIL_FIELDS = {"rating", "license", "allow_public_comments", "allow_viewer_collections", "hide_stats"}
SWITCHES = ("keep_source", "allow_public_comments", "allow_viewer_collections", "hide_stats")
PRESETS = {"embed_preset": "embed", "page_preset": "watch", "theme_preset": "theme"}
FIELDS = DETAIL_FIELDS | PRESETS.keys() | {"keep_source", "link_expiry_days", "auto_caption_language"}
FIELD = "upload_metadata"


def validate(body, con=None):
    from library_details import validate_license

    if not isinstance(body, dict) or body.keys() - FIELDS:
        abort(400, "Choose valid upload metadata defaults.")
    if "rating" in body:
        content_rating.validate({"rating": body["rating"]})
    if "license" in body:
        validate_license(body["license"])
    if any(key in body and type(body[key]) is not bool for key in SWITCHES):
        abort(400, "Choose valid viewer and privacy preferences.")
    if "link_expiry_days" in body:
        days = body["link_expiry_days"]
        if type(days) is not int or days not in (0, 1, 7, 30):
            abort(400, "Choose a supported viewer link expiration.")
    if (language := body.get("auto_caption_language")) is not None:
        if not isinstance(language, str) or not subtitles.LANGUAGE.fullmatch(language):
            abort(400, "Enter a caption language tag such as en or es.")
        body = body | {"auto_caption_language": language.lower()}
    for field, surface in PRESETS.items():
        if (name := body.get(field)) is None:
            continue
        if not isinstance(name, str) or not 1 <= len(name) <= 80:
            abort(400, "Choose an available appearance preset.")
        found = None
        if con is not None:
            found = theme_preset(con, name) if field == "theme_preset" else preset(con, surface, name)
        if con is not None and not found:
            abort(400, "Choose an available appearance preset.")
    return body


def preset(con, surface, name):
    return con.execute("SELECT settings FROM video_appearance_preset WHERE surface=? AND name=?",
                       (surface, name)).fetchone()


def theme_preset(con, name):
    if name is None:
        return None
    row = preset(con, "watch", name)
    if row is not None:
        return row
    try:
        import unified_presets
        values = unified_presets.theme_settings(con, name)
    except sqlite3.OperationalError:
        values = None
    return {"settings": json.dumps(values)} if values is not None else None


def appearance_presets(con):
    result = {"watch": [], "embed": [], "theme": []}
    for row in con.execute("SELECT surface,name FROM video_appearance_preset ORDER BY name COLLATE NOCASE"):
        result[row["surface"]].append(row["name"])
    result["theme"] = list(result["watch"])
    seen = {name.casefold() for name in result["theme"]}
    try:
        rows = con.execute(
            """SELECT name FROM workspace_preset WHERE kind='theme'
               ORDER BY name COLLATE NOCASE"""
        ).fetchall()
    except sqlite3.OperationalError:
        rows = []
    for row in rows:
        name = row["name"]
        folded = name.casefold()
        if folded in seen:
            continue
        seen.add(folded)
        result["theme"].append(name)
    return result


def apply_appearance(con, uid, metadata):
    import library_appearance as appearance

    embed = preset(con, "embed", metadata.get("embed_preset"))
    embed_settings = safe_json.loads(embed["settings"]) if embed else None
    if isinstance(embed_settings, dict):
        appearance.store(con, uid, "embed", embed_settings)
    page = preset(con, "watch", metadata.get("page_preset"))
    theme = theme_preset(con, metadata.get("theme_preset"))
    page_settings = safe_json.loads(page["settings"]) if page else None
    theme_settings = safe_json.loads(theme["settings"]) if theme else None
    if isinstance(page_settings, dict) or isinstance(theme_settings, dict):
        values = appearance.surface_defaults("watch")
        if isinstance(page_settings, dict):
            values.update(page_settings)
        if isinstance(theme_settings, dict):
            values.pop("custom_font", None)
            values.update({key: theme_settings[key] for key in appearance.PAGE_FIELDS | {"custom_font"} if key in theme_settings})
        appearance.store(con, uid, "watch", values)


def folder_defaults(con, folder):
    """Apply ancestor overrides from the root down, leaving unspecified fields inherited."""
    if not folder:
        return {}, {}
    rows = con.execute("""WITH RECURSIVE ancestors(id,parent,distance) AS (
            SELECT id,parent,0 FROM library_folder WHERE id=?
            UNION ALL
            SELECT f.id,f.parent,a.distance+1 FROM library_folder f JOIN ancestors a ON f.id=a.parent
        ) SELECT a.id,p.settings FROM ancestors a JOIN library_folder_upload_metadata p ON p.folder=a.id
        ORDER BY a.distance DESC""", (folder,))
    own, effective = {}, {}
    for row in rows:
        choices = safe_json.loads(row["settings"])
        if not isinstance(choices, dict):
            continue
        effective.update(choices)
        if row["id"] == folder:
            own = choices
    return own, effective


def save_folder_defaults(con, folder, values):
    values = validate(values, con)
    if values:
        con.execute("""INSERT INTO library_folder_upload_metadata VALUES(?,?)
                       ON CONFLICT(folder) DO UPDATE SET settings=excluded.settings""", (folder, json.dumps(values)))
    else:
        con.execute("DELETE FROM library_folder_upload_metadata WHERE folder=?", (folder,))
