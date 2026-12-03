"""Opt-in local organization directory and copied-invitation member roster.

This records one local organization, explicit workspace enrollment and a
member roster. Membership is metadata only. It creates no workspace accounts,
sessions, grants or policy, and it never reads or changes a workspace library.
"""

import hashlib
import json
import os
import re
import secrets
import sqlite3
import time
from contextlib import closing
from uuid import UUID, uuid4

from flask import abort, jsonify, make_response, render_template, request

import desktop_workspaces


DATABASE = "organization.sqlite"
NAME_LIMIT = 80
INVITE_SECONDS = 7 * 24 * 60 * 60
TOKEN = re.compile(r"[A-Za-z0-9_-]{43}")
POLICY_TITLE = "Contributor private sharing"
POLICY_DESCRIPTION = (
    "Contributors and Viewers may share only privately. Embed settings, "
    "external publishing and direct file links are unavailable to them. "
    "Existing public links and current visibility are not changed."
)
POLICY_RULES = {
    "contributor": {
        "modes": ["private"],
        "domains": False,
        "outbound": False,
        "file_links": False,
    },
}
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
CREATE TABLE IF NOT EXISTS organization_policy(
 organization TEXT PRIMARY KEY REFERENCES organization(id) ON DELETE CASCADE,
 revision TEXT NOT NULL,
 enabled INTEGER NOT NULL CHECK(enabled IN (0,1)),
 rules TEXT NOT NULL,
 updated_by TEXT NOT NULL,
 updated REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS organization_policy_decision(
 organization TEXT NOT NULL REFERENCES organization(id) ON DELETE CASCADE,
 workspace TEXT NOT NULL,
 policy_revision TEXT NOT NULL,
 workspace_revision TEXT NOT NULL,
 state TEXT NOT NULL CHECK(state IN ('accepted','declined')),
 actor TEXT NOT NULL,
 updated REAL NOT NULL,
 PRIMARY KEY(organization, workspace)
);
CREATE TABLE IF NOT EXISTS organization_member(
 id TEXT PRIMARY KEY,
 organization TEXT NOT NULL REFERENCES organization(id) ON DELETE CASCADE,
 name TEXT NOT NULL,
 role TEXT NOT NULL CHECK(role IN ('owner','member')),
 state TEXT NOT NULL CHECK(state IN ('invited','active','suspended','removed')),
 joined REAL,
 removed REAL,
 revision TEXT NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS organization_one_owner
 ON organization_member(organization)
 WHERE state='active' AND role='owner';
CREATE TABLE IF NOT EXISTS organization_invitation(
 id TEXT PRIMARY KEY,
 organization TEXT NOT NULL REFERENCES organization(id) ON DELETE CASCADE,
 member TEXT NOT NULL REFERENCES organization_member(id) ON DELETE CASCADE,
 token_hash TEXT NOT NULL UNIQUE,
 expires REAL NOT NULL,
 invited_by TEXT NOT NULL,
 created REAL NOT NULL,
 UNIQUE(organization,member)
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


def _policy(con, organization):
    row = con.execute(
        "SELECT * FROM organization_policy WHERE organization=?",
        (organization,),
    ).fetchone()
    if row is None:
        return dict(enabled=False, revision="", rules=POLICY_RULES)
    try:
        rules = json.loads(row["rules"])
    except (TypeError, ValueError):
        rules = POLICY_RULES
    return dict(enabled=bool(row["enabled"]), revision=row["revision"],
                rules=rules, updated=row["updated"])


def _policy_decision(con, organization, workspace, policy_revision,
                     workspace_revision):
    if not policy_revision or workspace_revision is None:
        return "pending"
    row = con.execute(
        """SELECT state,policy_revision,workspace_revision
           FROM organization_policy_decision
           WHERE organization=? AND workspace=?""",
        (organization, workspace),
    ).fetchone()
    if (
        row is None
        or row["policy_revision"] != policy_revision
        or row["workspace_revision"] != workspace_revision
    ):
        return "pending"
    return row["state"]


def _policy_payload(con, organization, current_row, owner_view):
    policy = _policy(con, organization)
    if not policy["enabled"]:
        policy.update(decision=None, states={} if owner_view else None)
        return policy
    current_id = current_row["workspace"] if current_row else None
    policy["decision"] = (
        _policy_decision(
            con, organization, current_id, policy["revision"],
            current_row["revision"],
        )
        if current_row else None
    )
    if not owner_view:
        policy["states"] = None
        return policy
    rows = con.execute(
        """SELECT workspace,revision FROM organization_workspace
           WHERE organization=? AND state='active'""",
        (organization,),
    ).fetchall()
    policy["states"] = {
        row["workspace"]: _policy_decision(
            con, organization, row["workspace"], policy["revision"],
            row["revision"],
        )
        for row in rows
    }
    return policy


def _token_hash(token):
    return hashlib.sha256(token.encode("ascii")).hexdigest()


def _member_name(body):
    name = body.get("name") if isinstance(body, dict) else None
    if not isinstance(name, str):
        abort(400, "Enter a member name.")
    name = name.strip()
    if not 1 <= len(name) <= NAME_LIMIT or any(ord(character) < 32 for character in name):
        abort(400, "Enter a member name of up to 80 characters.")
    return name


def _members(con, organization):
    rows = con.execute(
        """SELECT m.id,m.name,m.role,m.state,m.joined,i.expires AS invite_expires
           FROM organization_member m
           LEFT JOIN organization_invitation i ON i.member=m.id
           WHERE m.organization=? AND m.state<>'removed'
           ORDER BY CASE m.role WHEN 'owner' THEN 0 ELSE 1 END,
                    m.name COLLATE NOCASE, m.id""",
        (organization,),
    ).fetchall()
    return [dict(id=row["id"], name=row["name"], role=row["role"],
                 state=row["state"], joined=row["joined"],
                 invite_expires=row["invite_expires"]) for row in rows]


def _ensure_owner(con, organization, workspace):
    row = con.execute(
        """SELECT * FROM organization_member
           WHERE organization=? AND role='owner' LIMIT 1""",
        (organization["id"],),
    ).fetchone()
    if row is not None:
        return row
    identity = desktop_workspaces.workspace_identity(workspace)
    actor = "workspace:" + (identity["id"] if identity else "unknown")
    now = time.time()
    identifier = uuid4().hex
    con.execute(
        """INSERT INTO organization_member
           (id,organization,name,role,state,joined,removed,revision)
           VALUES(?,?,?,'owner','active',?,NULL,?)""",
        (identifier, organization["id"],
         _stored_name(workspace) or organization["name"], now, uuid4().hex),
    )
    con.execute(
        "UPDATE organization SET revision=? WHERE id=?",
        (uuid4().hex, organization["id"]),
    )
    _audit(con, organization["id"], actor, "owner_registered", None, "owner")
    return con.execute(
        "SELECT * FROM organization_member WHERE id=?", (identifier,)
    ).fetchone()


def _member(con, organization, target):
    try:
        identifier = UUID(target).hex
    except ValueError:
        abort(404)
    row = con.execute(
        """SELECT * FROM organization_member
           WHERE organization=? AND id=? AND state<>'removed'""",
        (organization["id"], identifier),
    ).fetchone()
    if row is None:
        abort(404)
    return row


def _invitation_path(token):
    return "/organization/join#" + token


def _invitation_url(token):
    return request.host_url.rstrip("/") + _invitation_path(token)


def _invitation_response(member, token):
    return dict(
        member=dict(id=member["id"], name=member["name"], role=member["role"],
                    state=member["state"]),
        path=_invitation_path(token),
        url=_invitation_url(token),
    )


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
            members=[],
            workspaces=[],
            events=[],
            policy=None,
        )

    if owner_view:
        _ensure_owner(con, organization, workspace)
        con.commit()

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
    policy = _policy_payload(con, organization["id"], current_row, owner_view)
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
        members=_members(con, organization["id"]) if owner_view else [],
        events=_events(con, organization["id"]) if owner_view else [],
        policy=dict(
            policy,
            title=POLICY_TITLE,
            description=POLICY_DESCRIPTION,
        ),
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
        members=[],
        workspaces=[],
        events=[],
        policy=None,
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


def sharing_policy(root, workspace):
    """Return the accepted organization sharing cap for one workspace, if any.

    This is a read-only view used by the workspace sharing-policy enforcement.
    Enrollment, policy revision and workspace revision must all still match an
    explicit owner decision. A changed policy never applies automatically.
    """
    database = _database(root)
    if not database.is_file():
        return None
    try:
        with closing(sqlite3.connect(database, timeout=5)) as con:
            con.row_factory = sqlite3.Row
            organization = _organization(con)
            if organization is None or organization["state"] != "active":
                return None
            workspace_row = con.execute(
                """SELECT * FROM organization_workspace
                   WHERE organization=? AND workspace=? AND state='active'""",
                (organization["id"], workspace),
            ).fetchone()
            if workspace_row is None:
                return None
            policy_row = con.execute(
                """SELECT * FROM organization_policy
                   WHERE organization=? AND enabled=1""",
                (organization["id"],),
            ).fetchone()
            if policy_row is None:
                return None
            decision = _policy_decision(
                con, organization["id"], workspace, policy_row["revision"],
                workspace_row["revision"],
            )
            try:
                rules = json.loads(policy_row["rules"])
            except (TypeError, ValueError):
                return None
            return dict(
                enabled=True,
                revision=policy_row["revision"],
                rules=rules,
                decision=decision,
                workspace_revision=workspace_row["revision"],
                title=POLICY_TITLE,
                description=POLICY_DESCRIPTION,
            )
    except sqlite3.Error:
        return None


class WorkspaceSharingPolicy:
    """Explicit workspace-owner acceptance of one immutable organization policy."""

    def __init__(self, root, workspace):
        self.root = root
        self.workspace = workspace

    def current(self):
        return sharing_policy(self.root, self.workspace)

    def decide(self, revision, accepted, actor):
        if not _database(self.root).is_file():
            abort(404)
        state = "accepted" if accepted else "declined"
        try:
            with closing(_connect(self.root)) as con:
                con.execute("BEGIN IMMEDIATE")
                organization = _organization(con)
                if organization is None or organization["state"] != "active":
                    con.rollback()
                    abort(404)
                workspace = con.execute(
                    """SELECT * FROM organization_workspace
                       WHERE organization=? AND workspace=? AND state='active'""",
                    (organization["id"], self.workspace),
                ).fetchone()
                if workspace is None:
                    con.rollback()
                    abort(409, "This workspace is not enrolled in the organization.")
                policy = con.execute(
                    """SELECT * FROM organization_policy
                       WHERE organization=? AND enabled=1""",
                    (organization["id"],),
                ).fetchone()
                if policy is None:
                    con.rollback()
                    abort(409, "The organization has not published a sharing policy.")
                if revision != policy["revision"]:
                    con.rollback()
                    abort(409, "The organization sharing policy changed. Reload before deciding.")
                con.execute(
                    """INSERT INTO organization_policy_decision
                       (organization,workspace,policy_revision,workspace_revision,
                        state,actor,updated)
                       VALUES(?,?,?,?,?,?,?)
                       ON CONFLICT(organization,workspace) DO UPDATE SET
                       policy_revision=excluded.policy_revision,
                       workspace_revision=excluded.workspace_revision,
                       state=excluded.state,actor=excluded.actor,
                       updated=excluded.updated""",
                    (organization["id"], self.workspace, policy["revision"],
                     workspace["revision"], state, actor, time.time()),
                )
                _audit(
                    con, organization["id"], actor,
                    "policy_accepted" if accepted else "policy_declined",
                    self.workspace, policy["revision"],
                )
                con.commit()
        except sqlite3.Error:
            abort(503, "Could not record the organization policy decision. Try again.")
        return self.current()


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
                con.execute(
                    """INSERT INTO organization_member
                       (id,organization,name,role,state,joined,removed,revision)
                       VALUES(?,?,?,'owner','active',?,NULL,?)""",
                    (uuid4().hex, identifier, _stored_name(workspace) or name,
                     now, uuid4().hex),
                )
                _audit(con, identifier, actor, "organization_created", identity["id"], name)
                _audit(con, identifier, actor, "workspace_enrolled", identity["id"])
                _audit(con, identifier, actor, "owner_registered", None, "owner")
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

    @shell.post("/desktop/api/organization/policy")
    def set_local_organization_policy():
        same_origin(False)
        authorized()
        if root != workspace:
            abort(403, "Publish the organization sharing policy from the primary workspace.")
        if not _database(root).is_file():
            abort(409, "Create the local organization from the primary workspace first.")
        body = request.get_json(silent=True)
        if not isinstance(body, dict) or type(body.get("enabled")) is not bool:
            abort(400, "Choose whether to publish the organization sharing policy.")
        revision = body.get("revision")
        if not isinstance(revision, str):
            abort(400, "Reload the organization before changing its sharing policy.")
        identity = desktop_workspaces.workspace_identity(workspace)
        actor = "workspace:" + (identity["id"] if identity else "unknown")
        try:
            with closing(_connect(root)) as con:
                con.execute("BEGIN IMMEDIATE")
                organization = _organization(con)
                if organization is None:
                    con.rollback()
                    abort(409, "Create the local organization from the primary workspace first.")
                current = con.execute(
                    "SELECT * FROM organization_policy WHERE organization=?",
                    (organization["id"],),
                ).fetchone()
                current_revision = current["revision"] if current else ""
                if revision != current_revision:
                    con.rollback()
                    abort(409, "The organization sharing policy changed. Reload before saving.")
                identifier = uuid4().hex
                con.execute(
                    """INSERT INTO organization_policy
                       (organization,revision,enabled,rules,updated_by,updated)
                       VALUES(?,?,?,?,?,?)
                       ON CONFLICT(organization) DO UPDATE SET
                       revision=excluded.revision,enabled=excluded.enabled,
                       rules=excluded.rules,updated_by=excluded.updated_by,
                       updated=excluded.updated""",
                    (organization["id"], identifier, int(body["enabled"]),
                     json.dumps(POLICY_RULES), actor, time.time()),
                )
                con.execute(
                    "UPDATE organization SET revision=? WHERE id=?",
                    (uuid4().hex, organization["id"]),
                )
                _audit(
                    con, organization["id"], actor,
                    "policy_published" if body["enabled"] else "policy_withdrawn",
                    None, identifier,
                )
                con.commit()
        except sqlite3.Error:
            abort(503, "Could not save the organization sharing policy. Try again.")
        with closing(_connect(root)) as con:
            return jsonify(_payload(con, root, workspace, True))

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
                    """DELETE FROM organization_policy_decision
                       WHERE organization=? AND workspace=?""",
                    (organization["id"], identity["id"]),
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
                        """DELETE FROM organization_policy_decision
                           WHERE organization=? AND workspace=?""",
                        (organization["id"], identifier),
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

    @shell.get("/desktop/api/organization/members")
    def list_organization_members():
        same_origin(False)
        authorized()
        if root != workspace:
            abort(403, "Manage organization members from the primary workspace.")
        if not _database(root).is_file():
            abort(404)
        with closing(_connect(root)) as con:
            organization = _organization(con)
            if organization is None:
                abort(404)
            _ensure_owner(con, organization, workspace)
            con.commit()
            return jsonify(members=_members(con, organization["id"]))

    @shell.post("/desktop/api/organization/members")
    def invite_organization_member():
        same_origin(False)
        authorized()
        if root != workspace:
            abort(403, "Manage organization members from the primary workspace.")
        if not _database(root).is_file():
            abort(409, "Create the local organization from the primary workspace first.")
        body = request.get_json(silent=True)
        if not isinstance(body, dict) or body.get("role", "member") != "member":
            abort(400, "Organization invitations are for members only.")
        name = _member_name(body)
        token = secrets.token_urlsafe(32)
        now = time.time()
        expires = now + INVITE_SECONDS
        try:
            with closing(_connect(root)) as con:
                con.execute("BEGIN IMMEDIATE")
                organization = _organization(con)
                if organization is None:
                    con.rollback()
                    abort(409, "Create the local organization from the primary workspace first.")
                owner = _ensure_owner(con, organization, workspace)
                member = uuid4().hex
                con.execute(
                    """INSERT INTO organization_member
                       (id,organization,name,role,state,joined,removed,revision)
                       VALUES(?,?,?,'member','invited',NULL,NULL,?)""",
                    (member, organization["id"], name, uuid4().hex),
                )
                con.execute(
                    """INSERT INTO organization_invitation
                       (id,organization,member,token_hash,expires,invited_by,created)
                       VALUES(?,?,?,?,?,?,?)""",
                    (uuid4().hex, organization["id"], member, _token_hash(token),
                     expires, owner["id"], now),
                )
                con.execute(
                    "UPDATE organization SET revision=? WHERE id=?",
                    (uuid4().hex, organization["id"]),
                )
                _audit(con, organization["id"], "member:" + owner["id"],
                       "member_invited", None, "member")
                con.commit()
                row = con.execute(
                    "SELECT * FROM organization_member WHERE id=?", (member,)
                ).fetchone()
        except sqlite3.Error:
            abort(503, "Could not invite this member. Try again.")
        return jsonify(_invitation_response(row, token)), 201

    @shell.post("/desktop/api/organization/members/<string:target>/invite")
    def resend_organization_invitation(target):
        same_origin(False)
        authorized()
        if root != workspace:
            abort(403, "Manage organization members from the primary workspace.")
        if not _database(root).is_file():
            abort(404)
        token = secrets.token_urlsafe(32)
        now = time.time()
        expires = now + INVITE_SECONDS
        try:
            with closing(_connect(root)) as con:
                con.execute("BEGIN IMMEDIATE")
                organization = _organization(con)
                if organization is None:
                    con.rollback()
                    abort(404)
                member = _member(con, organization, target)
                if member["role"] == "owner":
                    con.rollback()
                    abort(409, "The organization owner cannot be invited.")
                if member["state"] != "invited":
                    con.rollback()
                    abort(409, "Only pending invitations can be resent.")
                owner = _ensure_owner(con, organization, workspace)
                con.execute(
                    """INSERT INTO organization_invitation
                       (id,organization,member,token_hash,expires,invited_by,created)
                       VALUES(?,?,?,?,?,?,?)
                       ON CONFLICT(organization,member) DO UPDATE SET
                       id=excluded.id,token_hash=excluded.token_hash,
                       expires=excluded.expires,invited_by=excluded.invited_by,
                       created=excluded.created""",
                    (uuid4().hex, organization["id"], member["id"],
                     _token_hash(token), expires, owner["id"], now),
                )
                con.execute(
                    "UPDATE organization SET revision=? WHERE id=?",
                    (uuid4().hex, organization["id"]),
                )
                _audit(con, organization["id"], "member:" + owner["id"],
                       "invitation_resent", None, "member")
                con.commit()
                row = con.execute(
                    "SELECT * FROM organization_member WHERE id=?", (member["id"],)
                ).fetchone()
        except sqlite3.Error:
            abort(503, "Could not resend this invitation. Try again.")
        return jsonify(_invitation_response(row, token))

    @shell.post("/desktop/api/organization/members/<string:target>/suspend")
    def suspend_organization_member(target):
        same_origin(False)
        authorized()
        if root != workspace:
            abort(403, "Manage organization members from the primary workspace.")
        if not _database(root).is_file():
            abort(404)
        try:
            with closing(_connect(root)) as con:
                con.execute("BEGIN IMMEDIATE")
                organization = _organization(con)
                if organization is None:
                    con.rollback()
                    abort(404)
                member = _member(con, organization, target)
                if member["role"] == "owner":
                    con.rollback()
                    abort(409, "The organization owner cannot be suspended.")
                if member["state"] != "active":
                    con.rollback()
                    abort(409, "Only active members can be suspended.")
                con.execute(
                    """UPDATE organization_member
                       SET state='suspended',revision=?
                       WHERE organization=? AND id=?""",
                    (uuid4().hex, organization["id"], member["id"]),
                )
                owner = _ensure_owner(con, organization, workspace)
                con.execute(
                    "UPDATE organization SET revision=? WHERE id=?",
                    (uuid4().hex, organization["id"]),
                )
                _audit(con, organization["id"], "member:" + owner["id"],
                       "member_suspended", None, "member")
                con.commit()
        except sqlite3.Error:
            abort(503, "Could not suspend this member. Try again.")
        with closing(_connect(root)) as con:
            return jsonify(_payload(con, root, workspace, True))

    @shell.post("/desktop/api/organization/members/<string:target>/reactivate")
    def reactivate_organization_member(target):
        same_origin(False)
        authorized()
        if root != workspace:
            abort(403, "Manage organization members from the primary workspace.")
        if not _database(root).is_file():
            abort(404)
        try:
            with closing(_connect(root)) as con:
                con.execute("BEGIN IMMEDIATE")
                organization = _organization(con)
                if organization is None:
                    con.rollback()
                    abort(404)
                member = _member(con, organization, target)
                if member["role"] == "owner":
                    con.rollback()
                    abort(409, "The organization owner is already active.")
                if member["state"] != "suspended":
                    con.rollback()
                    abort(409, "Only suspended members can be reactivated.")
                con.execute(
                    """UPDATE organization_member
                       SET state='active',revision=?
                       WHERE organization=? AND id=?""",
                    (uuid4().hex, organization["id"], member["id"]),
                )
                owner = _ensure_owner(con, organization, workspace)
                con.execute(
                    "UPDATE organization SET revision=? WHERE id=?",
                    (uuid4().hex, organization["id"]),
                )
                _audit(con, organization["id"], "member:" + owner["id"],
                       "member_reactivated", None, "member")
                con.commit()
        except sqlite3.Error:
            abort(503, "Could not reactivate this member. Try again.")
        with closing(_connect(root)) as con:
            return jsonify(_payload(con, root, workspace, True))

    @shell.delete("/desktop/api/organization/members/<string:target>")
    def remove_organization_member(target):
        same_origin(False)
        authorized()
        if root != workspace:
            abort(403, "Manage organization members from the primary workspace.")
        if not _database(root).is_file():
            abort(404)
        try:
            with closing(_connect(root)) as con:
                con.execute("BEGIN IMMEDIATE")
                organization = _organization(con)
                if organization is None:
                    con.rollback()
                    abort(404)
                member = _member(con, organization, target)
                if member["role"] == "owner":
                    con.rollback()
                    abort(409, "The organization owner cannot be removed.")
                con.execute(
                    """UPDATE organization_member
                       SET state='removed',removed=?,revision=?
                       WHERE organization=? AND id=?""",
                    (time.time(), uuid4().hex, organization["id"], member["id"]),
                )
                con.execute(
                    "DELETE FROM organization_invitation WHERE member=?",
                    (member["id"],),
                )
                owner = _ensure_owner(con, organization, workspace)
                con.execute(
                    "UPDATE organization SET revision=? WHERE id=?",
                    (uuid4().hex, organization["id"]),
                )
                _audit(con, organization["id"], "member:" + owner["id"],
                       "member_removed", None, "member")
                con.commit()
        except sqlite3.Error:
            abort(503, "Could not remove this member. Try again.")
        with closing(_connect(root)) as con:
            return jsonify(_payload(con, root, workspace, True))

    return local_organization


def register_claim(app, root, same_origin):
    """Register the copied-invitation claim page on the workspace app."""
    root = root.resolve()

    @app.get("/organization/join")
    def organization_join_page():
        response = make_response(render_template("organization_join.html"))
        response.headers["Cache-Control"] = "no-store"
        response.headers["Content-Security-Policy"] = "frame-ancestors 'none'"
        response.headers["Referrer-Policy"] = "no-referrer"
        response.headers["X-Frame-Options"] = "DENY"
        return response

    @app.post("/api/organization/join")
    def organization_join():
        same_origin(False)
        body = request.get_json(silent=True)
        token = body.get("token") if isinstance(body, dict) else None
        if not isinstance(token, str) or TOKEN.fullmatch(token) is None:
            abort(400, "Open the organization invitation again.")
        name = _member_name(body)
        if not _database(root).is_file():
            abort(404)
        digest = _token_hash(token)
        now = time.time()
        try:
            with closing(_connect(root)) as con:
                con.execute("BEGIN IMMEDIATE")
                invitation = con.execute(
                    """SELECT i.id AS invitation_id,i.organization,i.member,
                              i.expires,m.state AS member_state,m.role AS member_role,
                              o.name AS organization_name
                       FROM organization_invitation i
                       JOIN organization_member m ON m.id=i.member
                       JOIN organization o ON o.id=i.organization
                       WHERE i.token_hash=?""",
                    (digest,),
                ).fetchone()
                if (
                    invitation is None
                    or invitation["expires"] <= now
                    or invitation["member_state"] != "invited"
                    or invitation["member_role"] == "owner"
                ):
                    con.rollback()
                    abort(404)
                con.execute(
                    """UPDATE organization_member
                       SET name=?,state='active',joined=?,removed=NULL,revision=?
                       WHERE organization=? AND id=?""",
                    (name, now, uuid4().hex, invitation["organization"],
                     invitation["member"]),
                )
                con.execute(
                    "DELETE FROM organization_invitation WHERE id=?",
                    (invitation["invitation_id"],),
                )
                con.execute(
                    "UPDATE organization SET revision=? WHERE id=?",
                    (uuid4().hex, invitation["organization"]),
                )
                _audit(con, invitation["organization"],
                       "member:" + invitation["member"], "invitation_claimed",
                       None, "member")
                con.commit()
        except sqlite3.Error:
            abort(503, "Could not claim this invitation. Try again.")
        response = jsonify(dict(
            organization=invitation["organization_name"],
            member=dict(id=invitation["member"], name=name,
                        role="member", state="active"),
        ))
        response.headers["Referrer-Policy"] = "no-referrer"
        return response
