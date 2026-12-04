"""One independently revocable, organization-derived workspace access grant.

An active organization link records that a member and a destination workspace
account belong to the same person. It grants nothing by itself. A destination
workspace Owner may separately give one active link view-only access to one
private video. The grant is its own row, can be withdrawn on its own, and is
revalidated for every library, player and protected-media read.
"""

from contextlib import closing
import secrets
import sqlite3
import time
import uuid

from flask import abort

from browser_account_security import json_mutation, private, same_origin, secure_site
import desktop_workspaces
import library_privacy
import organization


TABLE = "organization_derived_access"
TEAM_HEADER = "X-CuePorch-Team"
SCHEMA = """
CREATE TABLE IF NOT EXISTS organization_derived_access(
 id TEXT PRIMARY KEY,
 organization TEXT NOT NULL REFERENCES organization(id) ON DELETE CASCADE,
 workspace TEXT NOT NULL,
 member TEXT NOT NULL REFERENCES organization_member(id) ON DELETE CASCADE,
 team_account TEXT NOT NULL,
 link TEXT NOT NULL REFERENCES organization_link(id) ON DELETE CASCADE,
 work TEXT NOT NULL,
 state TEXT NOT NULL CHECK(state IN ('active','withdrawn')),
 granted REAL NOT NULL,
 granted_by TEXT NOT NULL,
 withdrawn REAL,
 withdrawn_by TEXT NOT NULL DEFAULT '',
 revision TEXT NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS organization_derived_access_current
 ON organization_derived_access(organization, workspace, work)
 WHERE state='active';
CREATE UNIQUE INDEX IF NOT EXISTS organization_derived_access_account
 ON organization_derived_access(organization, workspace, team_account, work)
 WHERE state='active';
CREATE INDEX IF NOT EXISTS organization_derived_access_workspace
 ON organization_derived_access(organization, workspace, state);
"""


def _organization_root(collection):
    home = collection.parent
    if desktop_workspaces.nested(home):
        return home.parent.parent
    return home


def _ensure(con):
    con.executescript(SCHEMA)


def _read_only(root):
    database = root / organization.DATABASE
    if not database.is_file() or database.is_symlink():
        return None
    try:
        con = sqlite3.connect(database.resolve().as_uri() + "?mode=ro", uri=True, timeout=2)
    except (OSError, sqlite3.Error):
        return None
    con.row_factory = sqlite3.Row
    return con


def _has_table(con, name):
    return con.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)
    ).fetchone() is not None


def _organization_row(con):
    return organization._organization(con)


def _active_links(con, organization_id, workspace):
    return con.execute(
        """SELECT l.id,l.member,l.team_account,l.state,l.requested,l.decided,l.revision,
                  m.name AS member_name
           FROM organization_link l
           JOIN organization_member m ON m.id=l.member AND m.organization=l.organization
           JOIN organization_workspace w ON w.organization=l.organization AND w.workspace=l.workspace
           WHERE l.organization=? AND l.workspace=?
             AND l.state='active' AND m.state='active' AND w.state='active'
           ORDER BY l.requested,l.id""",
        (organization_id, workspace),
    ).fetchall()


def _active_grants(con, organization_id, workspace, team_account=None):
    if not _has_table(con, TABLE):
        return []
    sql = """SELECT g.id,g.work,g.member,g.team_account,g.link,g.granted,g.revision,
                    m.name AS member_name
             FROM organization_derived_access g
             JOIN organization_link l ON l.id=g.link AND l.organization=g.organization
             JOIN organization_member m ON m.id=g.member AND m.organization=g.organization
             JOIN organization_workspace w ON w.organization=g.organization AND w.workspace=g.workspace
             WHERE g.organization=? AND g.workspace=? AND g.state='active'
               AND l.state='active' AND l.member=g.member AND l.workspace=g.workspace
               AND l.team_account=g.team_account AND m.state='active' AND w.state='active'"""
    values = [organization_id, workspace]
    if team_account is not None:
        sql += " AND g.team_account=?"
        values.append(team_account)
    return con.execute(sql + " ORDER BY g.granted,g.id", values).fetchall()


def _workspace_grants(con, organization_id, workspace):
    """Active-state rows for this workspace, including inert ones.

    Inert rows must remain visible to the Owner so they can be withdrawn with
    an exact revision instead of silently reserving their work forever.
    """
    if not _has_table(con, TABLE):
        return []
    return con.execute(
        """SELECT g.id,g.workspace,g.work,g.member,g.team_account,g.link,g.granted,
                  g.revision,m.name AS member_name,
                  l.state AS link_state,l.member AS link_member,
                  l.workspace AS link_workspace,l.team_account AS link_team_account,
                  m.state AS member_state,w.state AS enrollment_state
           FROM organization_derived_access g
           LEFT JOIN organization_link l
             ON l.id=g.link AND l.organization=g.organization
           LEFT JOIN organization_member m
             ON m.id=g.member AND m.organization=g.organization
           LEFT JOIN organization_workspace w
             ON w.organization=g.organization AND w.workspace=g.workspace
           WHERE g.organization=? AND g.workspace=? AND g.state='active'
           ORDER BY g.granted,g.id""",
        (organization_id, workspace),
    ).fetchall()


def _grant_state(row):
    if row["member_state"] != "active":
        return False, "member_inactive"
    if row["enrollment_state"] != "active":
        return False, "workspace_inactive"
    if row["link_state"] != "active":
        return False, "link_inactive"
    if (row["link_member"] != row["member"]
            or row["link_workspace"] != row["workspace"]
            or row["link_team_account"] != row["team_account"]):
        return False, "link_changed"
    return True, "active"


def derived_works(collection, team_account):
    """Active works a workspace account may read only through this grant."""
    root = _organization_root(collection)
    identity = desktop_workspaces.workspace_identity(collection.parent)
    if identity is None:
        return set()
    con = _read_only(root)
    if con is None:
        return set()
    try:
        current = _organization_row(con)
        if current is None:
            return set()
        return {row["work"] for row in _active_grants(
            con, current["id"], identity["id"], team_account
        )}
    except sqlite3.Error:
        return set()
    finally:
        con.close()


def _grant_payload(row, title):
    effective, reason = _grant_state(row)
    return dict(
        id=row["id"],
        work=dict(id=row["work"], title=title),
        member=dict(id=row["member"], name=row["member_name"]),
        granted=row["granted"],
        revision=row["revision"],
        effective=effective,
        reason=reason,
    )


def register(app, tx, origin, root, title_for, member, team_works, *,
             secure=None, team_api="/api/team/organization-grants"):
    """Install the destination-Owner grant and withdrawal surface.

    The desktop shell keeps the organization-grant paths and its loopback
    HTTPS decision. The server passes its canonical-origin ``secure`` callback
    and a separate account-grant path so the desktop route stays absent.
    """

    def secured():
        return secure() if secure is not None else secure_site(origin)

    def request_member(con, secure):
        row = member(con, secure)
        if row is None:
            abort(401, "Sign in to your workspace account first.")
        if row["role"] != "owner":
            abort(403, "Only this workspace Owner can manage organization-derived access.")
        return row

    def status(con, actor):
        identity = desktop_workspaces.workspace_identity(root.parent)
        if identity is None:
            return dict(available=False, owner=actor["role"] == "owner",
                        works=[], grants=[])
        root_organization = _organization_root(root)
        org = _read_only(root_organization)
        if org is None:
            return dict(available=False, owner=actor["role"] == "owner",
                        works=[], grants=[])
        try:
            current = _organization_row(org)
            links = _active_links(org, current["id"], identity["id"]) if current else []
            grants = _workspace_grants(org, current["id"], identity["id"]) if current else []
        except sqlite3.Error:
            return dict(available=False, owner=actor["role"] == "owner",
                        links=[], works=[], grants=[])
        finally:
            org.close()

        own_link = any(row["team_account"] == actor["id"] for row in links)
        if actor["role"] != "owner":
            return dict(available=own_link, owner=False, links=[], works=[], grants=[])

        accounts = {
            row["id"]: row for row in con.execute(
                "SELECT id,name,email FROM team_member WHERE removed IS NULL"
            )
        }
        available_links = [
            dict(id=row["id"], member=dict(id=row["member"], name=row["member_name"]),
                 account=dict(id=row["team_account"],
                              name=accounts[row["team_account"]]["name"],
                              email=accounts[row["team_account"]]["email"]))
            for row in links if row["team_account"] in accounts
        ]
        available = team_works(con, actor)
        active = {row["work"] for row in grants}
        works = []
        for uid, item in available.items():
            if uid in active or library_privacy.current_settings(con, uid)["visibility"] != "private":
                continue
            works.append(dict(id=uid, title=title_for(con, item)))
        works.sort(key=lambda item: item["title"].casefold())
        grants = [
            _grant_payload(
                row,
                title_for(con, available[row["work"]])
                if row["work"] in available else "Unavailable video",
            )
            for row in grants
        ]
        return dict(available=bool(available_links), owner=True,
                    links=available_links, works=works, grants=grants)

    @app.get(team_api)
    def team_organization_grants():
        secure = secured()
        same_origin(secure)
        with tx() as con:
            actor = member(con, secure)
            if actor is None:
                abort(401, "Sign in to your workspace account first.")
            return private(status(con, actor))

    @app.post(team_api)
    def team_organization_grant():
        secure = secured()
        body = json_mutation(secure, TEAM_HEADER)
        work = body.get("work")
        link_id = body.get("link")
        if not isinstance(work, str) or not isinstance(link_id, str):
            abort(400, "Choose a linked account and a video from this workspace.")
        try:
            work = str(uuid.UUID(work))
        except ValueError:
            abort(400, "Choose a linked account and a video from this workspace.")
        if body.get("confirm") is not True:
            abort(400, "Confirm the organization-derived access grant.")
        with tx() as con:
            actor = request_member(con, secure)
            item = team_works(con, actor, work).get(work)
            if not item:
                abort(409, "That video is not available to share from this workspace.")
            if library_privacy.current_settings(con, work)["visibility"] != "private":
                abort(409, "Organization-derived access is limited to a private video.")

        identity = desktop_workspaces.workspace_identity(root.parent)
        if identity is None:
            abort(409, "This workspace has no stable identity yet.")
        root_organization = _organization_root(root)
        with closing(organization._connect(root_organization)) as org:
            _ensure(org)
            org.execute("BEGIN IMMEDIATE")
            try:
                current = _organization_row(org)
                if current is None:
                    abort(409, "This workspace is not enrolled in an organization.")
                link = next(
                    (row for row in _active_links(org, current["id"], identity["id"])
                     if row["id"] == link_id),
                    None,
                )
                if link is None:
                    abort(409, "Approve an active organization link before granting access.")
                existing = org.execute(
                    """SELECT 1 FROM organization_derived_access
                       WHERE organization=? AND workspace=? AND work=? AND state='active'""",
                    (current["id"], identity["id"], work),
                ).fetchone()
                if existing:
                    abort(409, "That video already has an organization-derived grant. "
                               "Withdraw it before granting again.")
                identifier = uuid.uuid4().hex
                revision = secrets.token_hex(16)
                granted = time.time()
                org.execute(
                    """INSERT INTO organization_derived_access
                       (id,organization,workspace,member,team_account,link,work,state,
                        granted,granted_by,revision)
                       VALUES(?,?,?,?,?,?,?,'active',?,?,?)""",
                    (identifier, current["id"], identity["id"], link["member"],
                     link["team_account"], link["id"], work, granted, actor["id"], revision),
                )
                organization._audit(
                    org, current["id"], "team:" + actor["id"], "access_granted",
                    identity["id"], work,
                )
                org.commit()
            except sqlite3.IntegrityError:
                org.rollback()
                abort(409, "That video already has an organization-derived grant. "
                           "Withdraw it before granting again.")
            except Exception:
                org.rollback()
                raise
        with tx() as con:
            actor = member(con, secure)
            created = dict(
                id=identifier,
                work=dict(id=work, title=title_for(con, item)),
                member=dict(id=link["member"], name=link["member_name"]),
                granted=granted,
                revision=revision,
                effective=True,
                reason="active",
            )
        return private(dict(grant=created), 201)

    @app.post(team_api + "/<identifier>/withdraw")
    def team_organization_grant_withdraw(identifier):
        secure = secured()
        body = json_mutation(secure, TEAM_HEADER)
        if not isinstance(body.get("revision"), str) or body.get("confirm") is not True:
            abort(400, "Confirm the organization-derived access withdrawal.")
        with tx() as con:
            actor = request_member(con, secure)
        identity = desktop_workspaces.workspace_identity(root.parent)
        if identity is None:
            abort(404)
        root_organization = _organization_root(root)
        with closing(organization._connect(root_organization)) as org:
            _ensure(org)
            org.execute("BEGIN IMMEDIATE")
            try:
                current = _organization_row(org)
                if current is None:
                    abort(404)
                grant = org.execute(
                    """SELECT * FROM organization_derived_access
                       WHERE id=? AND organization=? AND workspace=? AND state='active'""",
                    (identifier, current["id"], identity["id"]),
                ).fetchone()
                if grant is None:
                    abort(404)
                if grant["revision"] != body["revision"]:
                    abort(409, "Reload before withdrawing this grant.")
                updated = org.execute(
                    """UPDATE organization_derived_access
                       SET state='withdrawn',withdrawn=?,withdrawn_by=?,revision=?
                       WHERE id=? AND revision=?""",
                    (time.time(), actor["id"], secrets.token_hex(16),
                     identifier, body["revision"]),
                )
                if updated.rowcount != 1:
                    abort(409, "Reload before withdrawing this grant.")
                organization._audit(
                    org, current["id"], "team:" + actor["id"], "access_withdrawn",
                    identity["id"], grant["work"],
                )
                org.commit()
            except Exception:
                org.rollback()
                raise
        return private("", 204)
