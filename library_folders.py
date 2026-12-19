"""Operator library folders and organization, indexed by existing work IDs."""

import re
import uuid

from flask import abort, request
import library_folder_privacy
import library_privacy
from library_trash import hidden
from team_audit import note

SCHEMA = """
CREATE TABLE IF NOT EXISTS library_folder(
 id TEXT PRIMARY KEY, parent TEXT REFERENCES library_folder(id),
 name TEXT NOT NULL, color TEXT NOT NULL);
DROP INDEX IF EXISTS library_folder_sibling;
CREATE TABLE IF NOT EXISTS library_placement(
 work TEXT PRIMARY KEY, folder TEXT REFERENCES library_folder(id));
CREATE TABLE IF NOT EXISTS library_star(
 actor TEXT NOT NULL, kind TEXT NOT NULL CHECK(kind IN ('work','folder')),
 item TEXT NOT NULL, PRIMARY KEY(actor,kind,item));
"""


def import_source_folders(con, folders, entries):
    """Add missing folders and placements without changing local sharing rules."""
    usable = set()
    for folder in folders:
        uid, parent = folder["id"], folder["parent"]
        if hidden(con, "folder", uid):
            continue
        existing = con.execute("SELECT 1 FROM library_folder WHERE id=?", (uid,)).fetchone()
        if not existing and parent is not None and parent not in usable:
            continue
        con.execute(
            "INSERT OR IGNORE INTO library_folder(id,parent,name,color) VALUES(?,?,?,?)",
            (uid, parent, folder["name"], folder["color"]),
        )
        usable.add(uid)
    for entry in entries:
        uid, folder = entry["id"], entry.get("source_folder")
        if folder in usable and not hidden(con, "work", uid):
            con.execute("INSERT OR IGNORE INTO library_placement(work,folder) VALUES(?,?)", (uid, folder))


def visible_folders(con):
    return [
        {"id": row[0], "parent": row[1], "name": row[2]}
        for row in con.execute(
            "SELECT f.id, f.parent, f.name FROM library_folder f "
            "WHERE NOT EXISTS ("
            "  SELECT 1 FROM library_deleted_item "
            "  WHERE kind='folder' AND item=f.id"
            ") ORDER BY f.name COLLATE NOCASE, f.id"
        )
    ]


def save(con, body, folder=None, *, actor=None, moved=None):
    if not isinstance(body, dict):
        abort(400)
    name, color, parent = body.get("name"), body.get("color"), body.get("parent")
    if not isinstance(name, str) or not 1 <= len(name.strip()) <= 32:
        abort(400, "Folder names must contain 1 to 32 characters.")
    name = name.strip()
    if not isinstance(color, str) or not re.fullmatch(r"#[a-fA-F0-9]{6}", color):
        abort(400, "Use a six-digit folder color.")
    if parent is not None and not isinstance(parent, str):
        abort(400)
    uid = folder or uuid.uuid4().hex
    previous = None
    if folder:
        previous = con.execute("SELECT parent,name,color FROM library_folder WHERE id=?", (folder,)).fetchone()
        if not previous or hidden(con, "folder", folder):
            abort(404)
    ancestor = parent
    while ancestor is not None:
        if ancestor == uid:
            abort(409, "Choose a folder outside this branch.")
        row = con.execute(
            "SELECT parent FROM library_folder WHERE id=?", (ancestor,)
        ).fetchone()
        if row is None or hidden(con, "folder", ancestor):
            abort(404, "The selected folder no longer exists.")
        ancestor = row["parent"]
    if con.execute(
        """SELECT 1 FROM library_folder f
           LEFT JOIN library_deleted_item d ON d.kind='folder' AND d.item=f.id
           LEFT JOIN library_deletion trash ON trash.id=d.deletion
           WHERE f.parent IS ? AND f.name = ? COLLATE NOCASE AND f.id <> ?
           AND (d.item IS NULL OR trash.state='restoring')""",
        (parent, name, uid),
    ).fetchone():
        abort(409, "A folder with this name already exists here.")
    con.execute(
        """INSERT INTO library_folder(id,parent,name,color) VALUES(?,?,?,?)
           ON CONFLICT(id) DO UPDATE SET parent=excluded.parent,
           name=excluded.name,color=excluded.color""",
        (uid, parent, name, color),
    )
    if moved and previous and previous["parent"] != parent:
        moved(con, uid, actor)
    if actor and (not previous or (previous["parent"], previous["name"], previous["color"]) != (parent, name, color)):
        note(con, actor, "folder_changed" if previous else "folder_created", uid)
    return dict(
        id=uid, parent=parent, name=name, color=color
    ), 200 if folder else 201


def move(con, body, read_works, action, enforce_sharing, *, actor=None, authorize=None):
    if not isinstance(body, dict):
        abort(400)
    works, folder = body.get("works"), body.get("folder")
    if (
        not isinstance(works, list)
        or not works
        or any(not isinstance(work, str) for work in works)
        or (folder is not None and not isinstance(folder, str))
    ):
        abort(400)
    if authorize:
        authorize(con, works, folder)
    if folder is not None and (
        hidden(con, "folder", folder)
        or not con.execute(
            "SELECT 1 FROM library_folder WHERE id=?", (folder,)
        ).fetchone()
    ):
        abort(404, "The selected folder no longer exists.")
    available = {work["id"]: work for work in read_works()}
    if not set(works) <= available.keys() or any(
        hidden(con, "work", item) for item in works
    ):
        abort(404, "A selected work no longer exists.")
    if actor:
        for uid in dict.fromkeys(works):
            prior = con.execute("SELECT folder FROM library_placement WHERE work=?", (uid,)).fetchone()
            if (prior["folder"] if prior else None) != folder:
                action_name = ("video_moved" if available[uid].get("asset_type", "video") == "video"
                               else "library_item_moved")
                note(con, actor, action_name, uid)
    con.executemany(
        """INSERT INTO library_placement(work,folder) VALUES(?,?)
           ON CONFLICT(work) DO UPDATE SET folder=excluded.folder""",
        [(work, folder) for work in works],
    )
    library_folder_privacy.place_under_rule(con, action, (available[uid] for uid in set(works)), folder,
                                                enforce_sharing, actor=actor)


def register(app, tx, staff, action, read_works, enforce_sharing):
    @app.put("/api/library/star/<kind>/<item>")
    def set_star(kind, item):
        actor = staff()
        body = request.get_json()
        if not isinstance(body, dict) or type(body.get("starred")) is not bool:
            abort(400, "Specify whether this item is starred.")
        with tx() as con:
            if kind == "folder":
                exists = con.execute(
                    "SELECT 1 FROM library_folder WHERE id=?", (item,)
                ).fetchone()
            elif kind == "work":
                exists = any(work["id"] == item for work in read_works())
            else:
                abort(404)
            if not exists or hidden(con, kind, item):
                abort(404)
            if body["starred"]:
                con.execute(
                    "INSERT OR IGNORE INTO library_star VALUES(?,?,?)",
                    (actor, kind, item),
                )
            else:
                con.execute(
                    "DELETE FROM library_star WHERE actor=? AND kind=? AND item=?",
                    (actor, kind, item),
                )
        return "", 204

    @app.get("/api/library/folders")
    def library_folders():
        actor = staff()
        with tx() as con:
            return [
                dict(row)
                for row in con.execute(
                    """SELECT f.*, s.item IS NOT NULL AS starred
                       FROM library_folder f LEFT JOIN library_star s
                       ON s.kind='folder' AND s.item=f.id AND s.actor=?
                       WHERE NOT EXISTS(SELECT 1 FROM library_deleted_item d WHERE d.kind='folder' AND d.item=f.id)
                       ORDER BY f.name COLLATE NOCASE, f.id""",
                    (actor,),
                )
            ]

    def sync_moved_folder(con, uid, actor=None):
        if library_folder_privacy.closest(con, uid):
            library_folder_privacy.sync_branch(con, action, uid, {work["id"]: work for work in read_works()},
                                               enforce_sharing, actor=actor)
            library_privacy.apply_pending(con)

    @app.post("/api/library/folders")
    @app.put("/api/library/folders/<folder>")
    def save_folder(folder=None):
        actor = staff()
        body = request.get_json()
        with tx() as con:
            return save(con, body, folder, actor=actor, moved=sync_moved_folder)

    @app.put("/api/library/placement")
    def move_library_works():
        actor = staff()
        body = request.get_json()
        with tx() as con:
            move(con, body, read_works, action, enforce_sharing, actor=actor)
        return "", 204
