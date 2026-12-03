"""Opt-in local organization directory for independently stored workspaces.

This is deliberately only the directory slice. It records one local
organization and explicit workspace enrollment. It creates no members, roles,
sessions, grants or policy, and it never reads or changes a workspace library.
"""

import json
import os
import sqlite3
import time
from contextlib import closing
from uuid import UUID, uuid4

from flask import abort, jsonify, request

import desktop_workspaces


DATABASE = "organization.sqlite"
NAME_LIMIT = 80
SCHEMA = """
CREATE TABLE IF NOT EXISTS organization(
 id TEXT PRIMARY KEY,
 name TEXT NOT NULL,
 anchor_workspace TEXT NOT NULL UNIQUE,
 state TEXT NOT NULL CHECK(state IN ('active','closed')),
 revision TEXT NOT NULL,
 created REAL NOT NULL,
 created_by TEXT NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS organization_single ON organization((1));
CREATE TABLE IF NOT EXISTS organization_workspace(
 organization TEXT NOT NULL REFERENCES organization(id) ON DELETE CASCADE,
 workspace TEXT NOT NULL,
 name TEXT NOT NULL,
 enrolled REAL NOT NULL,
 state TEXT NOT NULL CHECK(state IN ('active','unenrolled')),
 revision TEXT NOT NULL,
 PRIMARY KEY(organization, workspace)
);
CREATE TABLE IF NOT EXISTS organization_event(
 sequence INTEGER PRIMARY KEY AUTOINCREMENT,
 organization TEXT NOT NULL,
 actor TEXT NOT NULL,
 action TEXT NOT NULL,
 workspace TEXT,
 detail TEXT NOT NULL DEFAULT '',
 at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS organization_event_time
 ON organization_event(organization, sequence);
"""


def _database(root):
    return root / DATABASE


def _connect(root):
    con = sqlite3.connect(_database(root), timeout=30)
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA foreign_keys=ON")
    con.executescript(SCHEMA)
    return con


def _organization(con):
    return con.execute("SELECT * FROM organization LIMIT 1").fetchone()


def _stored_name(directory):
    credential = directory / "operator.json"
    if credential.is_symlink() or not credential.is_file():
        return ""
    try:
        record = json.loads(credential.read_text(encoding="utf8"))
    except (OSError, ValueError):
        return ""
    name = record.get("institution") if isinstance(record, dict) else None
    return name.strip() if isinstance(name, str) and name.strip() else ""


def _inventory(root, wanted):
    """Map enrolled stable workspace IDs to their current local directory and name."""
    candidates = [root]
    children = root / "workspaces"
    if children.is_dir():
        candidates.extend(sorted(
            entry for entry in children.iterdir()
            if desktop_workspaces.WORKSPACE_ID.fullmatch(entry.name)
        ))
    found = {}
    conflicts = set()
    for directory in candidates:
        if directory.is_symlink() or not directory.is_dir():
            continue
        identity = desktop_workspaces.workspace_identity(directory)
        if identity is None or identity["id"] not in wanted:
            continue
        identifier = identity["id"]
        if identifier in found:
            conflicts.add(identifier)
            found.pop(identifier, None)
            continue
        if identifier in conflicts:
            continue
        credential = directory / "operator.json"
        if credential.is_symlink() or not credential.is_file():
            continue
        fallback = _stored_name(directory)
        if not fallback:
            continue
        found[identifier] = dict(
            directory=directory,
            name=desktop_workspaces.workspace_name(directory, fallback),
        )
    return found, conflicts


def _entry(row, inventory, conflicts, owner_view):
    identifier = row["workspace"]
    if identifier in conflicts:
        state = "conflict"
        name = row["name"]
    elif identifier in inventory:
        state = "active"
        name = inventory[identifier]["name"]
    else:
        state = "missing"
        name = row["name"]
    return dict(
        workspace=identifier,
        name=name,
        state=state,
        enrolled=row["enrolled"],
        revision=row["revision"],
        can_unenroll=owner_view,
    )


def _events(con, organization):
    rows = con.execute(
        """SELECT action,workspace,detail,at FROM organization_event
           WHERE organization=? ORDER BY sequence DESC LIMIT 40""",
        (organization,),
    ).fetchall()
    return [dict(action=row["action"], workspace=row["workspace"],
                 detail=row["detail"], at=row["at"]) for row in rows]


def _payload(con, root, workspace, owner_view):
    organization = _organization(con)
    current = desktop_workspaces.workspace_identity(workspace)
    current_id = current["id"] if current else None
    identity_missing = owner_view and current_id is None
    if organization is None:
        return dict(
            organization=None,
            owner_view=owner_view,
            can_create=owner_view,
            identity_missing=identity_missing,
            current=dict(
                workspace=current_id,
                enrolled=False,
                state="not_enrolled",
                can_enroll=False,
                can_unenroll=False,
            ),
            workspaces=[],
            events=[],
        )

    rows = con.execute(
        """SELECT * FROM organization_workspace
           WHERE organization=? AND state='active' ORDER BY name COLLATE NOCASE""",
        (organization["id"],),
    ).fetchall()
    current_row = next(
        (row for row in rows if current_id and row["workspace"] == current_id),
        None,
    )
    inventory, conflicts = (
        _inventory(root, {row["workspace"] for row in rows}) if owner_view else ({}, set())
    )
    entries = [_entry(row, inventory, conflicts, owner_view) for row in rows]
    if owner_view:
        entries.sort(key=lambda row: (row["name"].casefold(), row["workspace"]))
    return dict(
        organization=dict(
            id=organization["id"],
            name=organization["name"],
            revision=organization["revision"],
            created=organization["created"],
        ),
        owner_view=owner_view,
        can_create=False,
        identity_missing=identity_missing,
        current=dict(
            workspace=current_id,
            enrolled=current_row is not None,
            state=current_row["state"] if current_row else "not_enrolled",
            can_enroll=(
                not identity_missing
                and (current_row is None or current_row["state"] != "active")
            ),
            can_unenroll=current_row is not None,
        ),
        workspaces=entries if owner_view else [],
        events=_events(con, organization["id"]) if owner_view else [],
    )


def _empty_payload(root, workspace):
    owner_view = root == workspace
    current = desktop_workspaces.workspace_identity(workspace)
    return dict(
        organization=None,
        owner_view=owner_view,
        can_create=owner_view,
        identity_missing=owner_view and current is None,
        current=dict(
            workspace=current["id"] if current else None,
            enrolled=False,
            state="not_enrolled",
            can_enroll=False,
            can_unenroll=False,
        ),
        workspaces=[],
        events=[],
    )


def _audit(con, organization, actor, action, workspace, detail=""):
    con.execute(
        """INSERT INTO organization_event
           (organization,actor,action,workspace,detail,at) VALUES(?,?,?,?,?,?)""",
        (organization, actor, action, workspace, detail, time.time()),
    )


def _name(body):
    name = body.get("name") if isinstance(body, dict) else None
    if not isinstance(name, str):
        abort(400, "Enter an organization name.")
    name = name.strip()
    if not 1 <= len(name) <= NAME_LIMIT or any(ord(character) < 32 for character in name):
        abort(400, "Enter an organization name of up to 80 characters.")
    return name


def register(shell, root, workspace, initialized, owner, save, same_origin):
    """Register the local organization directory on the desktop shell."""
    root = root.resolve()
    workspace = workspace.resolve()

    def authorized():
        if not owner():
            abort(403, "Only the owner of this workspace can manage its organization directory.")

    @shell.get("/desktop/api/organization")
    def local_organization():
        same_origin(False)
        authorized()
        if not _database(root).is_file():
            return jsonify(_empty_payload(root, workspace))
        try:
            with closing(_connect(root)) as con:
                return jsonify(_payload(con, root, workspace, root == workspace))
        except sqlite3.Error:
            abort(503, "The local organization directory is unavailable. Try again.")

    @shell.post("/desktop/api/organization")
    def create_local_organization():
        same_origin(False)
        authorized()
        if root != workspace:
            abort(403, "Create the organization from the primary workspace.")
        if not initialized():
            abort(409, "Set up the primary workspace first.")
        if _database(root).exists():
            abort(409, "A local organization already exists on this computer.")
        name = _name(request.get_json(silent=True))
        identity = desktop_workspaces.workspace_identity(workspace, save, create=True)
        if identity is None:
            abort(409, "This workspace identity is unavailable. Restore workspace.json first.")
        now = time.time()
        try:
            with closing(_connect(root)) as con:
                con.execute("BEGIN IMMEDIATE")
                if _organization(con) is not None:
                    con.rollback()
                    abort(409, "A local organization already exists on this computer.")
                identifier = uuid4().hex
                actor = "workspace:" + identity["id"]
                con.execute(
                    """INSERT INTO organization
                       (id,name,anchor_workspace,state,revision,created,created_by)
                       VALUES(?,?,?,'active',?,?,?)""",
                    (identifier, name, identity["id"], uuid4().hex, now, actor),
                )
                con.execute(
                    """INSERT INTO organization_workspace
                       (organization,workspace,name,enrolled,state,revision)
                       VALUES(?,?,?,?,'active',?)""",
                    (identifier, identity["id"], _stored_name(workspace) or name,
                     now, uuid4().hex),
                )
                _audit(con, identifier, actor, "organization_created", identity["id"], name)
                _audit(con, identifier, actor, "workspace_enrolled", identity["id"])
                con.commit()
        except sqlite3.IntegrityError:
            abort(409, "A local organization already exists on this computer.")
        except sqlite3.Error:
            abort(503, "Could not save the local organization directory. Try again.")
        try:
            os.chmod(_database(root), 0o600)
        except OSError:
            pass
        with closing(_connect(root)) as con:
            return jsonify(_payload(con, root, workspace, True)), 201

    @shell.post("/desktop/api/organization/workspaces")
    def enroll_local_workspace():
        same_origin(False)
        authorized()
        if not _database(root).is_file():
            abort(409, "Create the local organization from the primary workspace first.")
        identity = desktop_workspaces.workspace_identity(workspace)
        if identity is None and root == workspace:
            abort(409, "Restore this workspace's workspace.json before enrolling it.")
        if identity is None:
            identity = desktop_workspaces.workspace_identity(workspace, save, create=True)
        if identity is None:
            abort(409, "This workspace identity is unavailable.")
        try:
            with closing(_connect(root)) as con:
                con.execute("BEGIN IMMEDIATE")
                organization = _organization(con)
                if organization is None:
                    con.rollback()
                    abort(409, "Create the local organization from the primary workspace first.")
                row = con.execute(
                    """SELECT * FROM organization_workspace
                       WHERE organization=? AND workspace=?""",
                    (organization["id"], identity["id"]),
                ).fetchone()
                if row is not None and row["state"] == "active":
                    con.rollback()
                    return jsonify(_payload(con, root, workspace, root == workspace))
                name = _stored_name(workspace) or organization["name"]
                if row is None:
                    con.execute(
                        """INSERT INTO organization_workspace
                           (organization,workspace,name,enrolled,state,revision)
                           VALUES(?,?,?,?,'active',?)""",
                        (organization["id"], identity["id"], name, time.time(),
                         uuid4().hex),
                    )
                else:
                    con.execute(
                        """UPDATE organization_workspace
                           SET name=?,enrolled=?,state='active',revision=?
                           WHERE organization=? AND workspace=?""",
                        (name, time.time(), uuid4().hex, organization["id"],
                         identity["id"]),
                    )
                con.execute(
                    "UPDATE organization SET revision=? WHERE id=?",
                    (uuid4().hex, organization["id"]),
                )
                _audit(con, organization["id"], "workspace:" + identity["id"],
                       "workspace_enrolled", identity["id"])
                con.commit()
        except sqlite3.Error:
            abort(503, "Could not enroll this workspace. Try again.")
        with closing(_connect(root)) as con:
            return jsonify(_payload(con, root, workspace, root == workspace))

    @shell.delete("/desktop/api/organization/workspaces/<string:target>")
    def unenroll_local_workspace(target):
        same_origin(False)
        authorized()
        if not _database(root).is_file():
            abort(404)
        try:
            identifier = UUID(target).hex
        except ValueError:
            abort(404)
        current = desktop_workspaces.workspace_identity(workspace)
        current_id = current["id"] if current else None
        owner_view = root == workspace
        if not owner_view and current_id != identifier:
            abort(403, "Only this workspace's owner or the organization owner can remove it.")
        try:
            with closing(_connect(root)) as con:
                con.execute("BEGIN IMMEDIATE")
                organization = _organization(con)
                if organization is None:
                    con.rollback()
                    abort(404)
                row = con.execute(
                    """SELECT * FROM organization_workspace
                       WHERE organization=? AND workspace=?""",
                    (organization["id"], identifier),
                ).fetchone()
                if row is None:
                    con.rollback()
                    abort(404)
                if row["state"] == "active":
                    con.execute(
                        """UPDATE organization_workspace
                           SET state='unenrolled',revision=?
                           WHERE organization=? AND workspace=?""",
                        (uuid4().hex, organization["id"], identifier),
                    )
                    con.execute(
                        "UPDATE organization SET revision=? WHERE id=?",
                        (uuid4().hex, organization["id"]),
                    )
                    _audit(con, organization["id"],
                           "workspace:" + (current_id or "unknown"),
                           "workspace_unenrolled", identifier)
                con.commit()
        except sqlite3.Error:
            abort(503, "Could not remove this workspace from the directory. Try again.")
        with closing(_connect(root)) as con:
            return jsonify(_payload(con, root, workspace, owner_view))

    return local_organization
