"""Export a verified portable collection plus human-readable institutional rights and mapping records."""

import argparse
import hashlib
import json
import os
import shutil
import sqlite3
import tempfile
from contextlib import closing
from pathlib import Path
from cueporch import checksum, dump, verify
from live_slide_recovery import copy_decks, has_table
from portable_live_bindings import export_bindings
from portable_governance import export_governance
from subtitle_translation_batches import export_history
from protected_dash_recovery import FOLDER as PROTECTED_DASH
import library_privacy
import safe_json


def decoded_legacy(raw, label, expected):
    value = safe_json.loads(raw)
    if not isinstance(value, expected):
        raise ValueError(f"Malformed legacy {label} JSON.")
    return value


def decoded_strings(raw, label):
    value = decoded_legacy(raw, label, list)
    if any(not isinstance(item, str) for item in value):
        raise ValueError(f"Malformed legacy {label} JSON.")
    return value


def export_presets(db, root):
    queries = {
        "video_appearance_preset": "SELECT surface,name,settings FROM video_appearance_preset ORDER BY surface,name",
        "viewer_form_preset": "SELECT name,settings FROM viewer_form_preset ORDER BY name",
        "review_defaults": "SELECT settings, password_hash IS NOT NULL AS requires_new_password FROM review_defaults",
        "library_upload_defaults": """SELECT actor,settings,password_hash IS NOT NULL AS requires_new_password
                                      FROM library_upload_defaults ORDER BY actor""",
        "workspace_preset": """SELECT id,kind,name,settings,revision,requires_password
                               FROM workspace_preset ORDER BY kind,name""",
    }
    presets = {}
    for name, query in queries.items():
        if not has_table(db, name):
            continue
        presets[name] = records = []
        for row in db.execute(query):
            raw = safe_json.loads(row["settings"])
            if not isinstance(raw, dict):
                continue
            record = dict(
                row,
                settings=(
                    safe_json.scrub(raw, ("password", "password_hash"))
                    if name == "workspace_preset" else raw
                ),
            )
            if "requires_new_password" in record:
                record["requires_new_password"] = bool(record["requires_new_password"])
            if "requires_password" in record:
                record["requires_password"] = bool(record["requires_password"])
            records.append(record)

    artwork = {}
    styles = [row["settings"] for key in ("video_appearance_preset", "review_defaults") for row in presets.get(key, [])]
    styles.extend(row["settings"].get("appearance", {}) for row in presets.get("viewer_form_preset", []))
    for row in presets.get("workspace_preset", []):
        styles.append(row["settings"])
        if isinstance(row["settings"].get("appearance"), dict):
            styles.append(row["settings"]["appearance"])
    for style in styles:
        if not isinstance(style, dict):
            continue
        for digest in (style.get("logo"), style.get("background_image")):
            if digest is None:
                continue
            if not isinstance(digest, str) or len(digest) != 64 or any(c not in "0123456789abcdef" for c in digest):
                raise ValueError("Malformed preset artwork digest.")
            if digest in artwork:
                continue
            image = db.execute("SELECT mime,content FROM review_logo WHERE digest=?", (digest,)).fetchone()
            if image is None or hashlib.sha256(image["content"]).hexdigest() != digest:
                raise ValueError("Preset artwork verification failed.")
            relative = Path("preset-artwork") / digest
            (root / relative).parent.mkdir(exist_ok=True)
            (root / relative).write_bytes(image["content"])
            artwork[digest] = dict(path=relative.as_posix(), mime=image["mime"])
    if artwork:
        presets["preset_artwork"] = artwork
    fonts = {}
    for style in styles:
        if not isinstance(style, dict):
            continue
        digest = style.get("custom_font")
        if digest is None:
            continue
        if not isinstance(digest, str) or len(digest) != 64 or any(c not in "0123456789abcdef" for c in digest):
            raise ValueError("Malformed preset font digest.")
        if digest in fonts:
            continue
        font = db.execute("SELECT mime,content FROM team_brand_font WHERE digest=?", (digest,)).fetchone()
        if font is None or hashlib.sha256(font["content"]).hexdigest() != digest:
            raise ValueError("Preset font verification failed.")
        extension = {"font/ttf": ".ttf", "font/otf": ".otf"}.get(font["mime"])
        if extension is None:
            raise ValueError("Unsupported preset font type.")
        relative = Path("preset-fonts") / (digest + extension)
        (root / relative).parent.mkdir(exist_ok=True)
        (root / relative).write_bytes(font["content"])
        if checksum(root / relative) != digest:
            raise ValueError("Preset font export verification failed.")
        fonts[digest] = dict(path=relative.as_posix(), mime=font["mime"])
    if fonts:
        presets["preset_fonts"] = fonts
    return presets


def export(collection, database, target):
    collection = collection.resolve()
    target = target.parent.resolve() / target.name
    if target.parent.is_relative_to(collection):
        raise ValueError("Choose an export directory outside the source collection")
    if target.exists():
        raise ValueError("Choose an unused export directory")
    target.parent.mkdir(parents=True, exist_ok=True)
    source_db = database.resolve()
    private_files = {
        source_db.with_name(source_db.name + suffix) for suffix in ("", "-journal", "-wal", "-shm")
    }
    private_files.add((database.parent / "operator.json").resolve())
    excluded = shutil.ignore_patterns("*.lock", ".render-*", PROTECTED_DASH)

    def exclude_private(directory, names):
        return excluded(directory, names) | {
            name for name in names if (Path(directory) / name).resolve() in private_files
        }

    with tempfile.TemporaryDirectory(dir=target.parent) as tmp:
        root = Path(tmp) / "export"
        root.mkdir(mode=0o700)
        shutil.copytree(collection, root / "collection", ignore=exclude_private)
        verify(root / "collection")
        with closing(
            sqlite3.connect(source_db.as_uri() + "?mode=ro", uri=True)
        ) as db:
            db.row_factory = sqlite3.Row
            db.execute("BEGIN")
            tables = {
                "approval_settings": "SELECT step,required FROM policy",
                "approval_decisions": "SELECT id,step,status,decision,actor,created FROM action",
                "screening_grants": "SELECT id,work,origin,starts,ends,agreement,audience,version,revoked FROM grant_access",
                "screening_holds": "SELECT case_id,work,active FROM case_hold",
                "stable_routes": "SELECT * FROM route",
                "publication_receipts": "SELECT work,revision,want_public,status,remote,kind FROM publication_job",
                "cases": "SELECT id,work FROM complaint",
                "case_history": "SELECT case_id,kind,details,actor,at FROM case_event",
            }
            if has_table(db, "team_member"):
                tables["team_member"] = "SELECT id,email,name,role,joined,removed FROM team_member"
            if has_table(db, "timeline_project"):
                tables["timeline_project"] = "SELECT id,actor,title,added,published FROM timeline_project"
            if has_table(db, "video_editor_project"):
                tables["video_editor_project"] = "SELECT work,actor,revision,base,contents,updated FROM video_editor_project"
            if has_table(db, "video_showcase"):
                tables["video_showcase"] = "SELECT id,slug,revision,settings,created FROM video_showcase"
            if has_table(db, "video_showcase_migration"):
                tables["video_showcase_migration"] = "SELECT source,showcase FROM video_showcase_migration"
            if has_table(db, "channel_playback_grant"):
                tables["channel_playback_grant"] = "SELECT channel_id,work,privacy_revision,revision,approval,access FROM channel_playback_grant"
            manifest = json.loads(
                (root / "collection" / "manifest.json").read_text(encoding="utf8")
            )
            owner = db.execute("SELECT institution FROM owner").fetchone()
            if not owner or owner[0] != manifest["institution"]:
                raise ValueError("Institution mismatch")
            record = {
                "schema": 1,
                "institution": owner[0],
                "collection": "collection/manifest.json",
            }
            for table in (
                "library_folder",
                "library_placement",
                "library_folder_upload_metadata",
                "library_star",
                "library_title",
                "library_video_details",
                "library_thumbnail",
                "library_embed_pages",
                "library_publication_time",
                "library_watch_later",
                "library_deletion",
                "library_purge",
                "library_deleted_item",
                "video_presentation",
                "video_rating_widget",
                "video_file_link",
                "team_work_grant",
                "team_folder_grant",
                "team_group",
                "team_group_member",
                "team_group_folder",
                "team_owned_work",
                "team_membership_event",
                "team_workspace_link",
                "team_workspace_link_group",
                "team_branding",
                "team_brand_kit",
                "team_brand_kit_revision",
                "creator_profile",
            ):
                if has_table(db, table):
                    tables[table] = "SELECT * FROM " + table
            for name, statement in tables.items():
                record[name] = [dict(row) for row in db.execute(statement)]
            if has_table(db, "subtitle_translation_batch"):
                record["subtitle_translation_batches"] = export_history(db)
            record.update(export_presets(db, root))
            record.update(export_bindings(db))
            record.update(export_governance(db))
            if has_table(db, "library_protected_media"):
                protected = {}
                rows = db.execute("""SELECT media.work,media.state,coalesce(media.active_source,media.source) AS retained,
                           privacy.settings FROM library_protected_media media
                           LEFT JOIN library_privacy privacy ON media.work=privacy.work ORDER BY media.work""")
                for row in rows:
                    privacy = library_privacy.decode_settings(row["settings"]) if row["settings"] else None
                    protected[row["work"]] = dict(work=row["work"], state=row["state"], retained=row["retained"],
                                                    privacy=privacy)
                if protected:
                    record["library_protected_media"] = list(protected.values())
                    for work in manifest["works"]:
                        if work["id"] in protected:
                            work["publication"] = "private"
                    dump(root / "collection" / "manifest.json", manifest)
            if has_table(db, "library_email_gif"):
                email_previews = []
                written = {}
                folder = root / "email-previews"
                for row in db.execute(
                    "SELECT id,work,version,start_ms,end_ms,bytes FROM library_email_gif ORDER BY work,id"
                ):
                    content = row["bytes"]
                    if not isinstance(content, (bytes, bytearray)):
                        raise ValueError("Malformed email preview payload.")
                    content = bytes(content)
                    if not (1 <= len(content) <= 8 * 1024 * 1024):
                        raise ValueError("Email preview size out of range.")
                    if content[:6] not in (b"GIF87a", b"GIF89a"):
                        raise ValueError("Email preview signature invalid.")
                    digest = hashlib.sha256(content).hexdigest()
                    if digest not in written:
                        folder.mkdir(exist_ok=True)
                        preview_file = folder / (digest + ".gif")
                        preview_file.write_bytes(content)
                        if checksum(preview_file) != digest:
                            raise ValueError("Email preview verification failed.")
                        written[digest] = preview_file.relative_to(root).as_posix()
                    email_previews.append({
                        "id": row["id"],
                        "work": row["work"],
                        "version": row["version"],
                        "start_ms": row["start_ms"],
                        "end_ms": row["end_ms"],
                        "path": written[digest],
                        "sha256": digest,
                        "size": len(content),
                    })
                record["library_email_gif"] = email_previews
            if has_table(db, "library_regional_availability"):
                from regional_availability import validated

                record["library_regional_availability"] = [
                    {"work": row["work"], "policy": validated(safe_json.loads(row["policy"]))}
                    for row in db.execute(
                        "SELECT work, policy FROM library_regional_availability ORDER BY work"
                    )
                ]
            for row in record.get("video_editor_project", []):
                row["contents"] = decoded_legacy(
                    row["contents"], "video editor project contents", dict
                )
            for row in record.get("library_embed_pages", []):
                row["pages"] = decoded_strings(row["pages"], "library embed pages")
            for row in record.get("library_video_details", []):
                row["metadata"] = decoded_legacy(
                    row["metadata"], "library video details metadata", dict
                )
            has_creator_display = has_table(db, "creator_profile_display")
            for row in record.get("creator_profile", []):
                row["links"] = decoded_strings(row["links"], "creator profile links")
                row["featured"] = decoded_strings(row["featured"], "creator profile featured")
                display = (db.execute("""SELECT location,show_upload_dates,avatar,work_metadata
                    FROM creator_profile_display WHERE member=?""", (row["member"],)).fetchone()
                    if has_creator_display else None)
                if display:
                    row.update(dict(display))
                    row["show_upload_dates"] = bool(row["show_upload_dates"])
                    row["work_metadata"] = decoded_legacy(
                        row["work_metadata"], "creator profile work metadata", dict
                    )
                    if digest := row["avatar"]:
                        image = db.execute("SELECT mime,content FROM creator_avatar WHERE digest=?", (digest,)).fetchone()
                        if image is None or hashlib.sha256(image["content"]).hexdigest() != digest:
                            raise ValueError("Creator avatar verification failed.")
                        folder = root / "creator-avatars"
                        folder.mkdir(exist_ok=True)
                        file = folder / digest
                        file.write_bytes(image["content"])
                        row["avatar_asset"] = dict(path=file.relative_to(root).as_posix(), mime=image["mime"])
            for row in record.get("video_file_link", []):
                raw = row["renditions"]
                if raw in (None, ""):
                    row["renditions"] = None
                else:
                    value = safe_json.loads(raw)
                    if value is None and isinstance(raw, str) and raw.strip() == "null":
                        row["renditions"] = None
                    elif not isinstance(value, list) or any(not isinstance(item, dict) for item in value):
                        raise ValueError("Malformed legacy video file link renditions JSON.")
                    else:
                        row["renditions"] = value
            for row in record.get("video_showcase", []):
                row["settings"] = decoded_legacy(row["settings"], "video showcase settings", dict)
            brands = list(record.get("team_branding", []))
            for row in record.get("team_brand_kit_revision", []):
                settings = decoded_legacy(
                    row["settings"], "team brand kit revision settings", dict
                )
                style = settings.get("style")
                if (not isinstance(style, dict)
                        or any(style.get(key) is not None and not isinstance(style.get(key), str)
                               for key in ("custom_font", "logo"))):
                    raise ValueError("Malformed legacy team brand kit revision settings JSON.")
                row["settings"] = settings
                brands.append(style)
            for brand in brands:
                if digest := brand.get("custom_font"):
                    font = db.execute("SELECT mime,content FROM team_brand_font WHERE digest=?", (digest,)).fetchone()
                    if font is None or hashlib.sha256(font["content"]).hexdigest() != digest:
                        raise ValueError("Workspace font verification failed.")
                    folder = root / "workspace-branding"
                    folder.mkdir(exist_ok=True)
                    extension = {"font/ttf": ".ttf", "font/otf": ".otf"}[font["mime"]]
                    file = folder / (digest + extension)
                    file.write_bytes(font["content"])
                    if checksum(file) != digest:
                        raise ValueError("Workspace font export verification failed.")
                    brand["font_asset"] = dict(path=file.relative_to(root).as_posix(), mime=font["mime"])
                if not (digest := brand.get("logo")):
                    continue
                image = db.execute("SELECT mime,content FROM review_logo WHERE digest=?", (digest,)).fetchone()
                if image is None:
                    raise ValueError("Missing workspace logo.")
                folder = root / "workspace-branding"
                folder.mkdir(exist_ok=True)
                file = folder / digest
                file.write_bytes(image["content"])
                if checksum(file) != digest:
                    raise ValueError("Workspace logo verification failed.")
                brand["artwork"] = dict(path=file.relative_to(root).as_posix(), mime=image["mime"])
            showcase_artwork = {}
            for row in record.get("video_showcase", []):
                settings = row["settings"]
                for key in ("logo", "feature_image", "channel_cover"):
                    digest = settings.get(key)
                    if not digest:
                        continue
                    if not isinstance(digest, str) or len(digest) != 64 or any(c not in "0123456789abcdef" for c in digest):
                        raise ValueError("Malformed showcase artwork digest.")
                    if digest in showcase_artwork:
                        continue
                    image = db.execute("SELECT mime,content FROM review_logo WHERE digest=?", (digest,)).fetchone()
                    if image is None:
                        raise ValueError("Missing showcase artwork.")
                    folder = root / "showcase-artwork"
                    folder.mkdir(exist_ok=True)
                    file = folder / digest
                    file.write_bytes(image["content"])
                    if checksum(file) != digest:
                        raise ValueError("Showcase artwork verification failed.")
                    showcase_artwork[digest] = {"path": file.relative_to(root).as_posix(), "mime": image["mime"]}
            if showcase_artwork:
                record["showcase_artwork"] = showcase_artwork
            if "video_rating_widget" in record:
                record["video_rating_summary"] = [dict(row) for row in db.execute(
                    """SELECT work,version,mode,score,count(*) AS responses FROM video_rating
                       GROUP BY work,version,mode,score ORDER BY work,version,mode,score"""
                )]
            for row in record.get("library_thumbnail", []):
                digest = row["object"]
                if checksum(root / "collection" / "objects" / digest) != digest:
                    raise ValueError("Thumbnail verification failed for " + row["work"])
            images = {}
            for row in record.get("video_presentation", []):
                values = decoded_legacy(
                    row["settings"], "video presentation settings", dict
                )
                cards, ending = values.get("cards"), values.get("ending")
                if (not isinstance(cards, list) or any(
                        not isinstance(card, dict)
                        or (card.get("image") is not None and not isinstance(card.get("image"), str))
                        for card in cards)
                        or not isinstance(ending, dict)
                        or (ending.get("image") is not None and not isinstance(ending.get("image"), str))):
                    raise ValueError("Malformed legacy video presentation settings JSON.")
                row["settings"] = values
                ids = {card.get("image") for card in cards}
                ids.add(ending.get("image"))
                for digest in ids - {None} - images.keys():
                    item = db.execute("SELECT mime,content FROM review_logo WHERE digest=?", (digest,)).fetchone()
                    if item is None:
                        raise ValueError("Missing interactivity artwork for " + row["work"])
                    folder = root / "interactivity-artwork"
                    folder.mkdir(exist_ok=True)
                    file = folder / digest
                    file.write_bytes(item["content"])
                    if checksum(file) != digest:
                        raise ValueError("Interactivity artwork verification failed for " + row["work"])
                    images[digest] = {"path": file.relative_to(root).as_posix(), "mime": item["mime"]}
            if images:
                record["interactivity_artwork"] = images
            live_scene_decks = None
            if has_table(db, "live_scene_deck"):
                live_scene_decks = [
                    dict(event=event, settings=decoded_legacy(
                        settings, "live scene deck settings", dict
                    ))
                    for event, settings in db.execute("SELECT event,settings FROM live_scene_deck")
                ]
            presentations = copy_decks(db, database.parent, root)
            if presentations:
                record["live_slide_decks"] = presentations
                if live_scene_decks is not None:
                    record["live_scene_decks"] = live_scene_decks
        dump(root / "rights-and-routes.json", record)
        dump(
            root / "SHA256.json",
            {
                f.relative_to(root).as_posix(): checksum(f)
                for f in root.rglob("*")
                if f.is_file()
            },
        )
        root.rename(target)
    return len(manifest["works"])


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("collection", type=Path)
    p.add_argument("database", type=Path)
    p.add_argument("target", type=Path)
    a = p.parse_args()
    print(export(a.collection, a.database, a.target), "works exported")
