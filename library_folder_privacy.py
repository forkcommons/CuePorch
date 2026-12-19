"""Folder-wide sharing rules for local library videos."""

import json

from flask import abort, request

import library_privacy as sharing
import library_upload_metadata as upload_metadata
from library_trash import hidden

SCHEMA = """
CREATE TABLE IF NOT EXISTS library_folder_privacy(
 folder TEXT PRIMARY KEY, settings TEXT NOT NULL, password_hash TEXT, policy_role TEXT);
""" + upload_metadata.SCHEMA


def initialize(con):
    columns = {row[1] for row in con.execute("PRAGMA table_info(library_folder_privacy)")}
    if "policy_role" not in columns:
        con.execute("ALTER TABLE library_folder_privacy ADD COLUMN policy_role TEXT")


def closest(con, folder):
    if not folder:
        return None
    return con.execute(
        """WITH RECURSIVE ancestors(id,parent,distance) AS (
               SELECT id,parent,0 FROM library_folder WHERE id=?
               UNION ALL
               SELECT f.id,f.parent,a.distance+1 FROM library_folder f JOIN ancestors a ON f.id=a.parent
           ) SELECT p.* FROM ancestors a JOIN library_folder_privacy p ON p.folder=a.id
           ORDER BY a.distance LIMIT 1""",
        (folder,),
    ).fetchone()


def apply_to_works(con, action, works, rule, enforce_sharing, *, actor=None):
    if not rule:
        return 0
    settings = sharing.decode_settings(rule["settings"])
    if settings is None:
        return 0
    affected = 0
    for work in works:
        if sharing.editable(work) and not sharing.protected_route(con, work["id"]):
            enforce_sharing(con, settings=settings, prior=sharing.current_settings(con, work["id"]),
                            work=work["id"])
            sharing.apply_settings(con, action, work, settings, rule["password_hash"], actor=actor)
            affected += 1
    return affected


def place_under_rule(con, action, works, destination, enforce_sharing, *, actor=None):
    apply_to_works(con, action, works, closest(con, destination), enforce_sharing, actor=actor)
    sharing.apply_pending(con)


def sync_branch(con, action, folder, works, enforce_sharing, inherited=None, *, actor=None):
    policy = closest(con, folder)
    if policy is None or (inherited is not None and policy["folder"] != inherited):
        return 0
    members = {
        row[0] for row in con.execute(
            "SELECT work FROM library_placement WHERE folder=?", (folder,)
        ) if not hidden(con, "work", row[0])
    }
    count = apply_to_works(con, action, (works[uid] for uid in members if uid in works), policy,
                           enforce_sharing, actor=actor)
    for (child,) in con.execute("SELECT id FROM library_folder WHERE parent=?", (folder,)).fetchall():
        if not hidden(con, "folder", child):
            count += sync_branch(con, action, child, works, enforce_sharing, inherited, actor=actor)
    return count


def register(app, tx, staff, action, read_works, sharing_access, enforce_sharing, team_actor=None):
    @app.route("/api/library/folders/<folder>/privacy", methods=["GET", "PUT"])
    def folder_privacy(folder):
        with tx() as con:
            if team_actor is not None:
                actor = team_actor(con, folder)
            else:
                actor = staff()
            if hidden(con, "folder", folder) or not con.execute(
                "SELECT 1 FROM library_folder WHERE id=?", (folder,)
            ).fetchone():
                abort(404)
            direct = con.execute("SELECT * FROM library_folder_privacy WHERE folder=?", (folder,)).fetchone()
            affected = 0
            if request.method == "PUT":
                body = request.get_json()
                if not isinstance(body, dict) or ("enabled" not in body and upload_metadata.FIELD not in body):
                    abort(400, "Choose whether this folder overrides upload privacy.")
                enabled = body.get("enabled")
                if "enabled" in body and type(enabled) is not bool:
                    abort(400, "Choose whether this folder overrides upload privacy.")
                if upload_metadata.FIELD in body:
                    upload_metadata.save_folder_defaults(con, folder, body[upload_metadata.FIELD])
                if enabled:
                    settings, password = sharing.requested_settings(body, direct["password_hash"] if direct else None)
                    prior = sharing.decode_settings(direct["settings"]) if direct else None
                    enforce_sharing(con, settings=settings, prior=prior, folder=folder)
                    con.execute(
                        """INSERT INTO library_folder_privacy(folder,settings,password_hash,policy_role)
                           VALUES(?,?,?,?) ON CONFLICT(folder) DO UPDATE SET
                           settings=excluded.settings,password_hash=excluded.password_hash,
                           policy_role=excluded.policy_role""",
                        (folder, json.dumps(settings), password,
                         sharing.policy_role_for_actor(con, actor)),
                    )
                    affected = sync_branch(con, action, folder, {work["id"]: work for work in read_works()},
                                           enforce_sharing, folder, actor=actor)
                    sharing.apply_pending(con)
                elif enabled is False:
                    con.execute("DELETE FROM library_folder_privacy WHERE folder=?", (folder,))
            effective = closest(con, folder)
            effective_settings = sharing.decode_settings(effective["settings"]) if effective else None
            own_metadata, inherited_metadata = upload_metadata.folder_defaults(con, folder)
            appearance_presets = upload_metadata.appearance_presets(con)
            allowed = sharing_access(con, folder=folder)
        return dict(
            enabled=bool(effective and effective["folder"] == folder),
            inherited=bool(effective and effective["folder"] != folder),
            settings=effective_settings if isinstance(effective_settings, dict) else None,
            has_password=bool(effective and effective["password_hash"]),
            upload_metadata=own_metadata,
            effective_upload_metadata=inherited_metadata,
            appearance_presets=appearance_presets,
            affected=affected,
            allowed=allowed,
        )
