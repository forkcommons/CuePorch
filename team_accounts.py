"""Team invitations, member sessions and private Library access."""

import csv
from datetime import datetime, timezone
import hashlib
import hmac
from io import StringIO
import json
import secrets
import time
import uuid

from flask import Response, abort, render_template, request, send_file, url_for
from werkzeug.security import check_password_hash, generate_password_hash

import account_email
import account_notices
import account_email_factor
import vimeo_team_roster
import team_saml
import team_scim
import team_group_roles
import team_invitation_reminders as reminders
import team_sessions
import account_recovery
import account_totp
import creator_profiles
import creator_private_mode
import event_series_team_access
import analytics_reports
import library_analytics
import network_runtime
import library_folders
import library_trash
import mail_relay
import media_bandwidth
import review_feedback
import team_analytics
from team_audit import MEDIA_OPERATIONS, note
import weekly_analytics_email
import team_workspaces
from browser_account_security import (TOKEN, email_key, json_mutation, password, private, same_origin,
                                      secure_site, token_hash, workspace_session, workspace_session_cookie)
from catalog import video_version_key
from library_privacy import blocked, can_view_region, current_settings, editable, playback, protected_route
from library_privacy import withdraw_creator_publication
import library_protected_media
import organization_access


SCHEMA = """
CREATE TABLE IF NOT EXISTS team_member(
 id TEXT PRIMARY KEY, email TEXT NOT NULL, name TEXT NOT NULL, role TEXT NOT NULL,
 password_hash TEXT NOT NULL, joined REAL NOT NULL, removed REAL);
CREATE UNIQUE INDEX IF NOT EXISTS team_active_email ON team_member(email) WHERE removed IS NULL;
CREATE UNIQUE INDEX IF NOT EXISTS team_active_owner ON team_member(role) WHERE removed IS NULL AND role='owner';
CREATE TABLE IF NOT EXISTS team_invitation(
 id TEXT PRIMARY KEY, email TEXT UNIQUE NOT NULL, role TEXT NOT NULL,
 token_hash TEXT UNIQUE NOT NULL, expires REAL NOT NULL);
CREATE TABLE IF NOT EXISTS team_session(token_hash TEXT PRIMARY KEY, member TEXT NOT NULL, expires REAL NOT NULL);
CREATE INDEX IF NOT EXISTS team_session_member ON team_session(member);
CREATE INDEX IF NOT EXISTS team_session_expiry ON team_session(expires);
CREATE TABLE IF NOT EXISTS team_member_suspension(
 member TEXT PRIMARY KEY REFERENCES team_member(id) ON DELETE CASCADE,
 reason TEXT NOT NULL DEFAULT '', at REAL NOT NULL);
CREATE TABLE IF NOT EXISTS team_auth_attempt(bucket TEXT PRIMARY KEY, expires REAL NOT NULL, attempts INTEGER NOT NULL);
CREATE INDEX IF NOT EXISTS team_auth_attempt_expiry ON team_auth_attempt(expires);
CREATE TABLE IF NOT EXISTS team_work_grant(member TEXT NOT NULL, work TEXT NOT NULL, PRIMARY KEY(member,work));
CREATE TABLE IF NOT EXISTS team_folder_grant(
 member TEXT NOT NULL REFERENCES team_member(id) ON DELETE CASCADE,
 folder TEXT NOT NULL REFERENCES library_folder(id) ON DELETE CASCADE,
 PRIMARY KEY(member,folder));
CREATE TABLE IF NOT EXISTS team_group(
 id TEXT PRIMARY KEY, name TEXT NOT NULL UNIQUE COLLATE NOCASE, revision TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS team_group_member(
 team_group TEXT NOT NULL REFERENCES team_group(id) ON DELETE CASCADE,
 member TEXT NOT NULL REFERENCES team_member(id) ON DELETE CASCADE, PRIMARY KEY(team_group,member));
CREATE INDEX IF NOT EXISTS team_groups_by_member ON team_group_member(member,team_group);
CREATE TABLE IF NOT EXISTS team_group_folder(
 team_group TEXT NOT NULL REFERENCES team_group(id) ON DELETE CASCADE,
 folder TEXT NOT NULL REFERENCES library_folder(id) ON DELETE CASCADE, PRIMARY KEY(team_group,folder));
CREATE TABLE IF NOT EXISTS team_owned_work(work TEXT PRIMARY KEY, member TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS team_owned_work_member ON team_owned_work(member);
CREATE TABLE IF NOT EXISTS team_membership_event(
 sequence INTEGER PRIMARY KEY, actor TEXT NOT NULL, action TEXT NOT NULL,
 subject TEXT NOT NULL, detail TEXT, at REAL NOT NULL);
""" + team_analytics.SCHEMA + creator_profiles.SCHEMA + creator_private_mode.SCHEMA + reminders.SCHEMA + weekly_analytics_email.SCHEMA
MANAGERS = ("owner", "admin")
CONTRIBUTORS = ("contributor", "contributor_plus")
ROLES = ("admin", *CONTRIBUTORS, "viewer")
CAPABILITIES = ("upload", "details", "media", "publish", "live", "comment", "folders")
WORK_CAPABILITIES = tuple(item for item in CAPABILITIES if item != "folders")
CAPABILITY_LABELS = {
    "upload": "Upload videos",
    "details": "Edit video details",
    "media": "Edit media, timeline and versions",
    "publish": "Publish, schedule and change sharing",
    "live": "Produce live events",
    "comment": "Comment and moderate",
    "folders": "Manage folders and subfolders",
}
ROLE_CAPABILITIES = {
    "owner": CAPABILITIES,
    "admin": CAPABILITIES,
    "contributor_plus": ("upload", "details", "media", "publish", "live", "comment"),
    "contributor": ("upload", "details", "publish", "comment"),
    "viewer": (),
}
LEGACY_EDIT_CAPABILITIES = ("details", "publish", "comment")
INVITE_SECONDS = 7 * 86400
SESSION_MARKER = "team-session"
MUTATION_HEADER = "X-CuePorch-Team"


def email_invitation(config, address, url, note):
    introduction = note + "\n\n" if note else ""
    accepted = mail_relay.deliver(config, address, "Your CuePorch team invitation",
                                 introduction + "Join the CuePorch team at:\n\n" + url +
                                 "\n\nThis private link expires in seven days and can be used once.\n")
    return "accepted" if accepted else "failed"


def initialize_permissions(con):
    reminders.initialize(con)
    con.execute("""CREATE TABLE IF NOT EXISTS team_member_role_override(
        member TEXT PRIMARY KEY REFERENCES team_member(id) ON DELETE CASCADE)""")
    for table in ("team_work_grant", "team_folder_grant", "team_group_folder"):
        columns = {row[1] for row in con.execute(f"PRAGMA table_info({table})")}
        if "permission" not in columns:
            con.execute(f"""ALTER TABLE {table} ADD COLUMN permission TEXT NOT NULL
                DEFAULT 'view' CHECK(permission IN ('view','edit'))""")
        if "can_comment" not in columns:
            con.execute(f"""ALTER TABLE {table} ADD COLUMN can_comment INTEGER NOT NULL
                DEFAULT 0 CHECK(can_comment IN (0,1))""")
        if "capabilities" not in columns:
            con.execute(f"""ALTER TABLE {table} ADD COLUMN capabilities TEXT NOT NULL
                DEFAULT ''""")

    for table in ("team_folder_grant", "team_group_folder"):
        if "can_manage" not in {row[1] for row in con.execute(f"PRAGMA table_info({table})")}:
            con.execute(f"""ALTER TABLE {table} ADD COLUMN can_manage INTEGER NOT NULL
                DEFAULT 0 CHECK(can_manage IN (0,1))""")
    initialize_suspension(con)


def initialize_suspension(con):
    con.execute("""CREATE TABLE IF NOT EXISTS team_member_suspension(
        member TEXT PRIMARY KEY REFERENCES team_member(id) ON DELETE CASCADE,
        reason TEXT NOT NULL DEFAULT '', at REAL NOT NULL)""")


def account_suspended(con, member_id):
    initialize_suspension(con)
    return con.execute("SELECT 1 FROM team_member_suspension WHERE member=?",
                       (member_id,)).fetchone() is not None


def active_member_condition(alias="m"):
    return (f"{alias}.removed IS NULL AND NOT EXISTS(SELECT 1 FROM team_member_suspension active_suspension "
            f"WHERE active_suspension.member={alias}.id)")


def active_member(con, member_id, columns="m.*"):
    """Return one non-removed, non-suspended member row, or None."""
    if not member_id:
        return None
    initialize_suspension(con)
    return con.execute(f"""SELECT {columns} FROM team_member m
        WHERE m.id=? AND {active_member_condition('m')}""", (member_id,)).fetchone()


def _table_exists(con, table):
    return con.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
                       (table,)).fetchone() is not None


def _cancel_member_jobs(con, member_id, reason=""):
    """Fail or cancel queued background work owned by an inactive member."""
    error = "Your team account is suspended." if reason == "suspended" else "Your team membership is no longer active."
    has_action = _table_exists(con, "action")

    if _table_exists(con, "social_publication"):
        actor = "team:" + member_id
        if has_action:
            con.execute("""UPDATE action SET status='canceled',decision=?
                WHERE status IN ('waiting','eligible') AND id IN (
                    SELECT id FROM social_publication WHERE actor=? AND state='queued')""",
                        ("suspended" if reason == "suspended" else "removed", actor))
        con.execute("""UPDATE social_publication
            SET state=CASE WHEN final_sent THEN 'unconfirmed' ELSE 'canceled' END,
                session=NULL,error=?
            WHERE actor=? AND state='queued'""", (error, actor))

    if _table_exists(con, "video_editor_job"):
        con.execute("""UPDATE video_editor_job SET state='failed',error=?
            WHERE actor=? AND state IN ('queued','rendering')""", (error, "team:" + member_id))

    if _table_exists(con, "library_ai_draft"):
        if has_action:
            con.execute("""UPDATE action SET status='canceled',decision=?
                WHERE status IN ('waiting','eligible','rejected') AND id IN (
                    SELECT id FROM library_ai_draft WHERE requested_member=?
                    AND state IN ('queued','running','rendering'))""",
                        ("suspended" if reason == "suspended" else "removed", member_id))
        con.execute("""UPDATE library_ai_draft SET state='blocked',error=?
            WHERE requested_member=? AND state IN ('queued','running','rendering')""",
                    (error, member_id))

    if _table_exists(con, "caption_job"):
        if has_action:
            con.execute("""UPDATE action SET status='canceled',decision=?
                WHERE status IN ('waiting','eligible','rejected') AND id IN (
                    SELECT id FROM caption_job WHERE requested_member=?
                    AND state IN ('queued','running'))""",
                        ("suspended" if reason == "suspended" else "removed", member_id))
        con.execute("""UPDATE caption_job SET state='blocked',error=?
            WHERE requested_member=? AND state IN ('queued','running')""", (error, member_id))

    if _table_exists(con, "live_series_translation"):
        if has_action:
            con.execute("""UPDATE action SET status='canceled',decision=?
                WHERE status IN ('waiting','eligible','rejected') AND id IN (
                    SELECT id FROM live_series_translation WHERE member=?
                    AND state IN ('queued','running'))""",
                        ("suspended" if reason == "suspended" else "removed", member_id))
        con.execute("""UPDATE live_series_translation SET state='blocked',error=?
            WHERE member=? AND state IN ('queued','running')""", (error, member_id))

    if _table_exists(con, "studio_script_job"):
        if has_action:
            con.execute("""UPDATE action SET status='canceled',decision=?
                WHERE status IN ('waiting','eligible','rejected') AND id IN (
                    SELECT id FROM studio_script_job WHERE requested_member=?
                    AND state IN ('queued','running'))""",
                        ("suspended" if reason == "suspended" else "removed", member_id))
        con.execute("""UPDATE studio_script_job SET state='blocked',error=?
            WHERE requested_member=? AND state IN ('queued','running')""", (error, member_id))


def suspend_account(con, member_id, reason="", at=None):
    """Suspend a workspace account without changing its stored workspace role."""
    initialize_suspension(con)
    existed = con.execute("SELECT 1 FROM team_member WHERE id=? AND removed IS NULL",
                          (member_id,)).fetchone() is not None
    if not existed:
        return False
    con.execute("""INSERT INTO team_member_suspension(member,reason,at) VALUES(?,?,?)
        ON CONFLICT(member) DO UPDATE SET reason=excluded.reason,at=excluded.at""",
                (member_id, str(reason or "")[:240], time.time() if at is None else at))
    con.execute("DELETE FROM team_session WHERE member=?", (member_id,))
    _cancel_member_jobs(con, member_id, "suspended")
    return True


def reactivate_account(con, member_id):
    initialize_suspension(con)
    return con.execute("DELETE FROM team_member_suspension WHERE member=?", (member_id,)).rowcount > 0


def _clear_member_credentials(con, member_id):
    """Delete every local credential and recovery record owned by one account."""
    scoped = (
        ("account_authenticator", ("team",)),
        ("account_recovery_code", ("team",)),
        ("account_email_factor", ("team",)),
        ("account_email_factor_challenge", ("team",)),
        ("account_verified_email", ("team", "team-address-change")),
        ("account_email_verification", ("team", "team-address-change")),
        ("account_password_reset", ("team", "team-address-change")),
        ("account_notice_preference", ("team", "team-address-change")),
        ("account_notice", ("team", "team-address-change")),
    )
    for table, scopes in scoped:
        if not _table_exists(con, table):
            continue
        placeholders = ",".join("?" for _ in scopes)
        con.execute(
            f"DELETE FROM {table} WHERE scope IN ({placeholders}) AND account=?",
            (*scopes, member_id),
        )
    if _table_exists(con, "team_session"):
        con.execute("DELETE FROM team_session WHERE member=?", (member_id,))


def _remove_member_connections(con, member_id):
    """Delete connected destinations and cancel their queued publications."""
    suffix = ":" + member_id
    for table in ("workspace_integration_attempt", "workspace_integration_connection"):
        if _table_exists(con, table):
            con.execute(
                f"DELETE FROM {table} WHERE substr(provider, -length(?))=?",
                (suffix, suffix),
            )
    if not _table_exists(con, "social_publication"):
        return
    columns = {row[1] for row in con.execute("PRAGMA table_info(social_publication)")}
    if "connection_owner" not in columns:
        return
    if _table_exists(con, "action"):
        con.execute(
            """UPDATE action SET status='canceled',decision='disconnect'
               WHERE status IN ('waiting','eligible')
                 AND id IN (SELECT id FROM social_publication
                            WHERE connection_owner=? AND state='queued')""",
            (member_id,),
        )
    con.execute(
        """UPDATE social_publication
           SET state=CASE WHEN final_sent THEN 'unconfirmed' ELSE 'canceled' END,
               session=NULL,error=?
           WHERE connection_owner=? AND state='queued'""",
        ("The destination account disconnected. Check its channel for any transfer already accepted.",
         member_id),
    )


def _clear_member_federation(con, member_id):
    """Remove SAML links/sessions and SCIM provisioning records for a removed account."""
    if _table_exists(con, "team_saml_identity"):
        subjects = [row[0] for row in con.execute(
            "SELECT subject FROM team_saml_identity WHERE member=?", (member_id,),
        )]
        if _table_exists(con, "team_saml_session"):
            if _table_exists(con, "team_session"):
                con.execute(
                    """DELETE FROM team_saml_session WHERE token_hash IN (
                           SELECT token_hash FROM team_session WHERE member=?)""",
                    (member_id,),
                )
            if subjects:
                placeholders = ",".join("?" for _ in subjects)
                con.execute(
                    f"DELETE FROM team_saml_session WHERE subject IN ({placeholders})",
                    subjects,
                )
        con.execute("DELETE FROM team_saml_identity WHERE member=?", (member_id,))
    elif _table_exists(con, "team_saml_session") and _table_exists(con, "team_session"):
        con.execute(
            """DELETE FROM team_saml_session WHERE token_hash IN (
                   SELECT token_hash FROM team_session WHERE member=?)""",
            (member_id,),
        )
    if _table_exists(con, "team_saml_private_mode"):
        con.execute("DELETE FROM team_saml_private_mode WHERE member=?", (member_id,))
    if _table_exists(con, "team_scim_user"):
        con.execute(
            "UPDATE team_scim_user SET deleted=1,modified=? WHERE member=?",
            (time.time(), member_id),
        )


def _revoke_member_access(con, member_id, *, remove_member_connections=None):
    _clear_member_credentials(con, member_id)
    if remove_member_connections is not None:
        remove_member_connections(con, member_id)
    else:
        _remove_member_connections(con, member_id)
    _cancel_member_jobs(con, member_id, "removed")
    con.execute("DELETE FROM team_member_suspension WHERE member=?", (member_id,))
    con.execute("DELETE FROM team_work_grant WHERE member=?", (member_id,))
    con.execute("DELETE FROM team_folder_grant WHERE member=?", (member_id,))
    con.execute("""UPDATE team_group SET revision=lower(hex(randomblob(16)))
        WHERE id IN (SELECT team_group FROM team_group_member WHERE member=?)""", (member_id,))
    con.execute("DELETE FROM team_group_member WHERE member=?", (member_id,))
    if _table_exists(con, "team_member_role_override"):
        con.execute("DELETE FROM team_member_role_override WHERE member=?", (member_id,))


def remove_account(con, member_id, at=None):
    """Remove one workspace account and revoke its stored workspace access."""
    initialize_suspension(con)
    row = con.execute("SELECT 1 FROM team_member WHERE id=? AND removed IS NULL",
                      (member_id,)).fetchone()
    if not row:
        return False
    con.execute("UPDATE team_member SET removed=?,password_hash='' WHERE id=?",
                (time.time() if at is None else at, member_id))
    _clear_member_federation(con, member_id)
    _revoke_member_access(con, member_id)
    return True


def set_account_role(con, member_id, role):
    """Change a workspace account role through an organization administrator."""
    if role not in ROLES:
        abort(400, "Choose Administrator, Contributor Plus, Contributor or Viewer.")
    row = con.execute("SELECT role FROM team_member WHERE id=? AND removed IS NULL",
                      (member_id,)).fetchone()
    if row is None:
        return None
    con.execute("UPDATE team_member SET role=? WHERE id=?", (role, member_id))
    team_group_roles.set_direct_role(con, member_id, True)
    return row["role"]


def permission_from(body, *, folder=False):
    permission = body.get("permission", "view")
    if permission not in (("view", "comment", "edit", "manage") if folder else ("view", "comment", "edit")):
        abort(400, "Choose an available permission.")
    return permission


def capabilities_from(body, *, folder=False):
    """Read an optional explicit capability list, preserving legacy callers."""
    if not isinstance(body, dict) or "capabilities" not in body:
        return None
    value = body["capabilities"]
    available = CAPABILITIES if folder else WORK_CAPABILITIES
    if (not isinstance(value, list)
            or any(not isinstance(item, str) or item not in available for item in value)):
        abort(400, "Choose the available folder capabilities." if folder
              else "Choose the available video capabilities.")
    selected = set(value)
    return [item for item in available if item in selected]


def _grant_capabilities(permission, can_comment, can_manage, raw, *, folder=False):
    if raw not in (None, ""):
        try:
            parsed = json.loads(raw)
        except (TypeError, ValueError):
            parsed = []
        available = CAPABILITIES if folder else WORK_CAPABILITIES
        if isinstance(parsed, list):
            return {item for item in parsed if isinstance(item, str) and item in available}
        return set()
    if folder and can_manage:
        return set(CAPABILITIES)
    if permission == "edit":
        return set(LEGACY_EDIT_CAPABILITIES)
    if can_comment or permission == "comment":
        return {"comment"}
    return set()


def _legacy_columns(capabilities, *, folder=False):
    caps = set(capabilities)
    can_comment = int("comment" in caps)
    if folder:
        can_manage = int("folders" in caps)
        edit = can_manage or bool(caps & {"details", "publish", "media"})
        return ("edit" if edit else "view", can_manage, can_comment)
    edit = bool(caps & {"details", "publish", "media"})
    return ("edit" if edit else "view", can_comment)


def _viewer_grant_capabilities(permission, can_comment, can_manage, raw):
    if raw not in (None, ""):
        try:
            parsed = json.loads(raw)
        except (TypeError, ValueError):
            parsed = []
        return {"comment"} if isinstance(parsed, list) and "comment" in parsed else set()
    return {"comment"} if can_comment or permission == "comment" else set()


def effective_role(con, member_id):
    if not member_id:
        return None
    row = active_member(con, member_id, columns=f"{team_group_roles.EFFECTIVE_ROLE} AS role")
    return row["role"] if row else None


def effective_folder_grants(con, member_id, *, role=None):
    """Folder id to the union of inherited capabilities for one member."""
    if role is None:
        role = effective_role(con, member_id)
    if role is None:
        return {}
    rows = con.execute("SELECT id,parent FROM library_folder").fetchall()
    parents = {}
    for row in rows:
        parents[row["id"]] = row["parent"]
    deleted = {row[0] for row in con.execute(
        "SELECT item FROM library_deleted_item WHERE kind='folder'")}
    roots = {}
    grants = list(con.execute("""SELECT folder,permission,can_comment,can_manage,capabilities
        FROM team_folder_grant WHERE member=?""", (member_id,)))
    grants.extend(con.execute("""SELECT f.folder,f.permission,f.can_comment,f.can_manage,f.capabilities
        FROM team_group_folder f JOIN team_group_member m ON m.team_group=f.team_group
        WHERE m.member=?""", (member_id,)))
    for row in grants:
        capabilities = (_viewer_grant_capabilities(row["permission"], row["can_comment"],
                                                   row["can_manage"], row["capabilities"])
                        if role == "viewer" else _grant_capabilities(
                            row["permission"], row["can_comment"], row["can_manage"],
                            row["capabilities"], folder=True))
        roots.setdefault(row["folder"], set()).update(capabilities)
    effective = {}
    for folder in parents:
        if folder in deleted:
            continue
        capabilities = set()
        inherited = False
        current_folder = folder
        while current_folder is not None:
            if current_folder in deleted:
                break
            if current_folder in roots:
                inherited = True
                capabilities.update(roots[current_folder])
            current_folder = parents.get(current_folder)
        if inherited:
            effective[folder] = capabilities
    return effective


def _folder_matches(permission, capabilities):
    if permission == "view":
        return True
    if permission == "manage":
        return "folders" in capabilities
    if permission == "edit":
        return bool(capabilities & {"details", "publish", "media"})
    if permission == "comment":
        return "comment" in capabilities
    if permission in CAPABILITIES:
        return permission in capabilities
    return False


def current(con, secure, *, touch=True):
    return current_digest(con, workspace_session("team", secure), touch=touch)


def current_digest(con, digest, *, touch=True):
    if not digest:
        return None
    now = team_sessions.clock()
    idle = team_sessions.idle_cutoff(con, now)
    row = con.execute(f"""SELECT m.id,m.name,m.email,{team_group_roles.EFFECTIVE_ROLE} AS role
        FROM team_session s JOIN team_member m ON m.id=s.member
        WHERE s.token_hash=? AND s.expires>? AND m.removed IS NULL AND
        NOT EXISTS(SELECT 1 FROM team_member_suspension sp WHERE sp.member=m.id) AND
        (? IS NULL OR s.last_active>?) AND
        (m.role<>'owner' OR NOT EXISTS(SELECT 1 FROM team_saml_session f WHERE f.token_hash=s.token_hash))""",
        (digest, now, idle, idle)).fetchone()
    if touch and row and idle is not None and not con.execute(
        "UPDATE team_session SET last_active=max(last_active,?) WHERE token_hash=? AND expires>? AND last_active>?",
        (now, digest, now, idle),
    ).rowcount:
        return None
    return row


def actor_id(member):
    return "team:" + member["id"]


def require_live_connection_manager(con, context, sharing_access):
    member_id = context.get("member")
    if member_id is None:
        return
    member = current(con, secure_site(context["origin"]))
    if (not member or member["id"] != member_id or member["role"] not in MANAGERS
            or not sharing_access(con, member)["outbound"]):
        abort(403, "Your workspace session cannot connect this live destination.")


def role_from(body):
    role = body.get("role")
    if role not in ROLES:
        abort(400, "Choose Administrator, Contributor Plus, Contributor or Viewer.")
    return role


def member_role(con, uid):
    row = active_member(con, uid, columns="m.role")
    if row is None:
        abort(404, "This member is no longer active.")
    return row[0]


def ownership(con, actor):
    row = con.execute("SELECT id FROM team_member WHERE role='owner' AND removed IS NULL").fetchone()
    uid = row["id"] if row else None
    return dict(owner=uid, can_transfer=actor == "operator" or (uid is not None and actor == "team:" + uid))


def roster(con):
    members = [dict(row, role_override=bool(row["role_override"])) for row in con.execute(f"""
        SELECT m.id,m.email,m.name,m.role,m.joined,m.removed,{team_group_roles.EFFECTIVE_ROLE} AS effective_role,
            EXISTS(SELECT 1 FROM team_member_role_override direct WHERE direct.member=m.id) AS role_override,
            EXISTS(SELECT 1 FROM team_member_suspension suspended WHERE suspended.member=m.id) AS suspended
        FROM team_member m ORDER BY m.removed IS NOT NULL,m.name,m.email""")]
    invitations = [dict(row) for row in con.execute("SELECT id,email,role,expires FROM team_invitation ORDER BY email")]
    return members, invitations


def spreadsheet_cell(value):
    return "'" + value if value.lstrip().startswith(("=", "+", "-", "@")) else value


def grant_available(con, uid):
    return not blocked(con, uid) and not con.execute("""SELECT 1 FROM library_peer_handoff
        WHERE work=? AND state='pending'""", (uid,)).fetchone()


def visible_folders(con):
    return con.execute("""WITH RECURSIVE paths(id,title) AS (
        SELECT id,name FROM library_folder WHERE parent IS NULL AND NOT EXISTS (
            SELECT 1 FROM library_deleted_item d WHERE d.kind='folder' AND d.item=library_folder.id)
        UNION ALL
        SELECT f.id,paths.title || ' / ' || f.name FROM library_folder f JOIN paths ON f.parent=paths.id
        WHERE NOT EXISTS (SELECT 1 FROM library_deleted_item d WHERE d.kind='folder' AND d.item=f.id)
    ) SELECT id,title FROM paths ORDER BY title COLLATE NOCASE,id""").fetchall()


def inherited_works(con, member, required="view"):
    grants = effective_folder_grants(con, member, role=effective_role(con, member))
    folders = {folder for folder, caps in grants.items() if _folder_matches(required, caps)}
    if not folders:
        return set()
    return {work for work, folder in con.execute("SELECT work,folder FROM library_placement")
            if folder in folders}


def granted_folders(con, member, permission):
    granted = {folder for folder, caps in effective_folder_grants(
        con, member, role=effective_role(con, member)).items()
               if _folder_matches(permission, caps)}
    return [dict(row) for row in visible_folders(con) if row["id"] in granted]


def editable_folders(con, member):
    return granted_folders(con, member, "edit")


def work_capabilities(con, member, work_id):
    """Capabilities a member holds for one work, including inherited grants."""
    role = effective_role(con, member["id"])
    if role is None:
        return set()
    if role in MANAGERS:
        return set(CAPABILITIES)
    if not grant_available(con, work_id):
        return set()
    capabilities = set()
    if role in CONTRIBUTORS:
        if con.execute("SELECT 1 FROM team_owned_work WHERE member=? AND work=?",
                       (member["id"], work_id)).fetchone():
            capabilities.update(ROLE_CAPABILITIES[role])
    grant = con.execute("""SELECT permission,can_comment,capabilities FROM team_work_grant
        WHERE member=? AND work=?""", (member["id"], work_id)).fetchone()
    if grant:
        values = (_viewer_grant_capabilities(grant["permission"], grant["can_comment"], 0, grant["capabilities"])
                  if role == "viewer" else _grant_capabilities(
                      grant["permission"], grant["can_comment"], 0, grant["capabilities"]))
        capabilities.update(values)
    placement = con.execute("SELECT folder FROM library_placement WHERE work=?", (work_id,)).fetchone()
    if placement and placement["folder"]:
        folder_caps = effective_folder_grants(con, member["id"], role=role).get(placement["folder"], set())
        capabilities.update(folder_caps)
    if role == "viewer":
        capabilities &= {"comment"}
    else:
        capabilities &= set(WORK_CAPABILITIES)
    return capabilities


def member_can(con, member, capability, work_id=None, *, folder=None):
    """Whether a team member can perform one creative capability."""
    if not member or capability not in CAPABILITIES:
        return False
    role = effective_role(con, member["id"])
    if role is None:
        return False
    if role in MANAGERS:
        return True
    if work_id is not None:
        return capability in work_capabilities(con, member, work_id)
    if folder is not None:
        caps = effective_folder_grants(con, member["id"], role=role).get(folder, set())
        return capability in caps
    if role not in CONTRIBUTORS:
        return False
    return capability in ROLE_CAPABILITIES.get(role, ())


def effective_member_capabilities(con, member):
    """Workspace-level capabilities plus every capability granted on a grant."""
    role = effective_role(con, member["id"])
    if role is None:
        return []
    if role in MANAGERS:
        return list(CAPABILITIES)
    caps = set(ROLE_CAPABILITIES.get(role, ()))
    for values in effective_folder_grants(con, member["id"], role=role).values():
        caps.update(values)
    for row in con.execute("""SELECT permission,can_comment,capabilities FROM team_work_grant
        WHERE member=?""", (member["id"],)):
        caps.update(_viewer_grant_capabilities(row["permission"], row["can_comment"], 0, row["capabilities"])
                    if role == "viewer" else _grant_capabilities(
                        row["permission"], row["can_comment"], 0, row["capabilities"]))
    if role == "viewer":
        caps &= {"comment"}
    return [item for item in CAPABILITIES if item in caps]



def group_selection(values, available, label):
    if not isinstance(values, list) or any(not isinstance(value, str) for value in values):
        abort(400, f"Choose {label} from this workspace.")
    selection = set(values)
    if not selection <= available:
        abort(409, f"Reload the group. Some {label} are unavailable.")
    return selection


def register(app, tx, origin, key, workspace_brand, operator_name, read_works, title_for, root, public_listing,
             entry_payload, sharing_access, remove_member_connections, protection, viewing_preferences, action, enforce_sharing):
    trusted_proxies = library_analytics.configured_proxies()
    rate_key = hmac.digest(key.encode(), b"CuePorch team attempts", "sha256")
    dummy = generate_password_hash(secrets.token_urlsafe(24))
    invitation_mail = mail_relay.configured(origin)
    reminder_key = hmac.digest(key.encode(), b"CuePorch email invitation token", "sha256")
    app.extensions["stop_team_invitation_reminders"] = reminders.start(
        app, tx, invitation_mail, origin, reminder_key, INVITE_SECONDS
    )

    def limit(con, operation, subject=""):
        now = time.time()
        peer = network_runtime.client_ip()
        con.execute("DELETE FROM team_auth_attempt WHERE expires<=?", (now,))
        checks = ((peer, 120), (peer + "|" + subject, 12)) if subject else ((peer, 60),)
        for value, maximum in checks:
            bucket = hmac.new(rate_key, (operation + "|" + value).encode(), hashlib.sha256).hexdigest()
            row = con.execute("SELECT attempts FROM team_auth_attempt WHERE bucket=?", (bucket,)).fetchone()
            if row and row[0] >= maximum:
                abort(429, "Too many attempts. Try again later.")
            con.execute("""INSERT INTO team_auth_attempt VALUES(?,?,1) ON CONFLICT(bucket)
                DO UPDATE SET attempts=attempts+1""", (bucket, now + 600))

    def mutation(secure):
        return json_mutation(secure, MUTATION_HEADER)

    def manager(con):
        actor = operator_name(con)
        if not actor:
            abort(403, "Team administration requires Administrator access.")
        return actor

    def member(con, secure):
        row = current(con, secure)
        if not row:
            abort(401, "Sign in to your team account.")
        return row

    def set_session_cookie(response, secure, token):
        lifetime = None
        if token:
            with tx() as con:
                lifetime = team_sessions.cookie_age(con)
        return workspace_session_cookie(response, "team", secure, lifetime, token)

    def session_response(body, secure, token=None, status=200):
        return set_session_cookie(private(body, status), secure, token)

    def private_mode_account(con, actor):
        if actor["role"] not in (*CONTRIBUTORS, *MANAGERS):
            abort(403)
        return dict(actor) | dict(con.execute(
            "SELECT password_hash FROM team_member WHERE id=?", (actor["id"],)).fetchone())

    def private_mode_confirmation(con, account, session):
        if team_saml.allows_password(con, account):
            return "password"
        if session and team_saml.configured(con)[1]["enabled"] and con.execute(
            "SELECT 1 FROM team_saml_session WHERE token_hash=?", (session,)
        ).fetchone():
            return "saml"
        return None

    def apply_private_mode(con, actor, enabled, revision):
        uid = actor["id"]
        impact = creator_private_mode.preview(con, uid)
        if impact["revision"] != revision:
            abort(409, "The Private Mode preview changed. Review it again before confirming.")
        if impact["enabled"] != enabled:
            con.execute("""INSERT INTO creator_private_mode VALUES(?,?,?) ON CONFLICT(member)
                DO UPDATE SET enabled=excluded.enabled,revision=excluded.revision""",
                (uid, enabled, uuid.uuid4().hex))
            if enabled:
                con.execute("UPDATE creator_profile SET visible=0,revision=? WHERE member=? AND visible=1",
                            (uuid.uuid4().hex, uid))
                withdraw_creator_publication(con, uid)
            note(con, actor_id(actor), "creator_private_mode_enabled" if enabled else "creator_private_mode_disabled", uid)
        return creator_private_mode.preview(con, uid)

    def confirm_saml_private_mode(con, confirmation, linked):
        active = current_digest(con, confirmation["session"])
        if not active or active["id"] != linked or linked != confirmation["member"]:
            abort(403, "Your team session changed. Review the Private Mode change again.")
        account = private_mode_account(con, active)
        if private_mode_confirmation(con, account, confirmation["session"]) != "saml":
            abort(403, "Your team sign-in policy changed. Review the Private Mode change again.")
        apply_private_mode(con, active, bool(confirmation["enabled"]), confirmation["impact"])

    saml_available, start_saml_confirmation = team_saml.register(
        app, tx, origin, operator_name, ownership, mutation, team_sessions.issue, set_session_cookie, note, limit,
        confirm_saml_private_mode,
    )
    team_sessions.register(app, tx, origin, manager, note)

    def security_account(con, secure):
        uid = member(con, secure)["id"]
        return con.execute("SELECT id,email,password_hash FROM team_member WHERE id=?", (uid,)).fetchone()

    def rotate_security_session(con, uid, secure):
        federated = con.execute("""SELECT s.expires FROM team_session s JOIN team_saml_session f USING(token_hash)
                                 WHERE s.member=? AND s.token_hash=?""", (uid, workspace_session("team", secure))).fetchone()
        con.execute("DELETE FROM team_session WHERE member=?", (uid,))
        token = team_sessions.issue(con, uid, secure)
        if federated:
            team_saml.mark_session(con, token, federated["expires"])
        return token

    def note_authenticator(con, actor, enabled):
        note(con, actor_id(actor), "authenticator_enabled" if enabled else "authenticator_disabled", actor["id"])

    authenticator = account_totp.register(
        app, tx, "team", key, lambda: secure_site(origin), mutation, security_account, limit, rotate_security_session,
        set_session_cookie,
        note_authenticator,
    )
    email_security = account_email.register(
        app, tx, "team", key, origin, lambda: secure_site(origin), mutation, security_account, limit,
        lambda con, actor: note(con, actor_id(actor), "email_verified", actor["id"]),
    )
    address_change = account_email.EmailVerification("team-address-change", key, origin)
    app.extensions["stop_weekly_analytics_email"] = weekly_analytics_email.register(
        app, tx, origin, lambda: secure_site(origin), mutation, member, email_security, read_works, MANAGERS,
    )
    account_notices.register_preferences(app, tx, "team", lambda: secure_site(origin), mutation, member, email_security)
    email_factor = account_email_factor.register(
        app, tx, email_security, authenticator, lambda: secure_site(origin), mutation, security_account, limit,
        rotate_security_session,
        set_session_cookie,
        lambda con, actor, enabled: note(con, actor_id(actor),
                                         "email_factor_enabled" if enabled else "email_factor_disabled", actor["id"]),
    )

    def reset_password(con, uid, encoded):
        con.execute("UPDATE team_member SET password_hash=? WHERE id=? AND removed IS NULL", (encoded, uid))
        con.execute("DELETE FROM team_session WHERE member=?", (uid,))
        note(con, "team:" + uid, "password_recovered", uid)

    def password_account(con, address):
        actor = con.execute("SELECT id,email,role,password_hash FROM team_member WHERE email=? AND removed IS NULL",
                            (address,)).fetchone()
        return actor if team_saml.allows_password(con, actor) else None

    account_recovery.register(
        app, tx, "team", origin, email_security, lambda: secure_site(origin), mutation,
        password_account,
        limit, authenticator, reset_password,
    )

    def clear_local_credentials(con, uid):
        _clear_member_credentials(con, uid)

    def revoke_member_access(con, uid):
        _revoke_member_access(con, uid, remove_member_connections=remove_member_connections)

    def delete_group(con, uid):
        con.execute("DELETE FROM team_group_member WHERE team_group=?", (uid,))
        con.execute("DELETE FROM team_group_folder WHERE team_group=?", (uid,))
        con.execute("""UPDATE team_workspace_link SET revision=lower(hex(randomblob(16)))
            WHERE id IN (SELECT workspace FROM team_workspace_link_group WHERE team_group=?)""", (uid,))
        con.execute("DELETE FROM team_workspace_link_group WHERE team_group=?", (uid,))
        con.execute("DELETE FROM team_scim_group WHERE team_group=?", (uid,))
        con.execute("DELETE FROM team_saml_group WHERE team_group=?", (uid,))
        con.execute("DELETE FROM team_group_role WHERE team_group=?", (uid,))
        con.execute("DELETE FROM team_group WHERE id=?", (uid,))

    team_scim.register(app, tx, origin, operator_name, ownership, mutation, note, revoke_member_access,
                       clear_local_credentials, delete_group)

    def eligible_works(con, ids=None):
        return {work["id"]: work for work in read_works() if (ids is None or work["id"] in ids)
                and playback(work) and grant_available(con, work["id"])}

    def shared_ids(con, uid):
        return {row[0] for row in con.execute("SELECT work FROM team_work_grant WHERE member=?", (uid,))}

    def can_edit(con, row, uid):
        if not row or not grant_available(con, uid):
            return False
        return member_can(con, row, "details", work_id=uid)

    def can_comment(con, row, uid):
        if not row or not grant_available(con, uid):
            return False
        return member_can(con, row, "comment", work_id=uid)

    def authorize_editor(con, uid, *, advanced=False, capability="details", require_json=True):
        if operator_name(con):
            return False
        secure = secure_site(origin)
        same_origin(secure)
        if request.method != "GET":
            if require_json:
                mutation(secure)
            elif request.headers.get(MUTATION_HEADER) != "1":
                abort(403)
        if request.headers.get("Authorization") != "Bearer " + SESSION_MARKER:
            abort(403)
        row = current(con, secure)
        if (not row or not member_can(con, row, capability, work_id=uid)
                or (advanced and row["role"] != "contributor_plus")):
            abort(404)
        return True

    @app.get("/team/join")
    def team_join_page():
        secure_site(origin)
        return private(render_template("team_sign_in.html", brand=workspace_brand(), joining=True))

    @app.get("/team")
    def team_sign_in_page():
        secure = secure_site(origin)
        from team_sharing_policy import search_prohibited
        team_signed_in = False
        digest = workspace_session("team", secure)
        with tx() as con:
            public_search = not search_prohibited(con)
            if digest:
                team_signed_in = bool(current_digest(con, digest))
        series_continue = event_series_team_access.continuation()
        return private(
            render_template(
                "team_sign_in.html",
                brand=workspace_brand(),
                joining=False, public_search=public_search,
                team_signed_in=team_signed_in,
                can_recover=bool(email_security.config),
                saml_available=saml_available(),
                series_continue=series_continue,
            )
        )

    @app.get("/team/members")
    def team_members_page():
        secure = secure_site(origin)
        manager_session = False
        team_signed_in = False
        if digest := workspace_session("team", secure):
            with tx() as con:
                member = current_digest(con, digest)
                team_signed_in = bool(member)
                manager_session = bool(member and member["role"] in MANAGERS)
        return private(render_template("team_members.html", brand=workspace_brand(),
                                       manager_session=manager_session, team_signed_in=team_signed_in,
                                       invitation_mail=bool(invitation_mail),
                                       can_recover=bool(email_security.config),
                                       saml_available=saml_available(),
                                       capability_labels=CAPABILITY_LABELS))

    @app.get("/api/team/account")
    def team_account():
        secure = secure_site(origin)
        same_origin(secure)
        with tx() as con:
            row = member(con, secure)
            return private(dict(
                row,
                capabilities=effective_member_capabilities(con, row),
                role_capabilities=list(ROLE_CAPABILITIES.get(row["role"], ())),
                workspaces=team_workspaces.linked_workspaces(con, row),
            ))

    def account_editing(con, actor):
        from team_sharing_policy import account_editing_limited

        if account_editing_limited(con):
            return "Your workspace limits changes to your team account name and email."
        if con.execute("""SELECT 1 FROM team_scim_user WHERE member=? AND deleted=0
            UNION ALL SELECT 1 FROM team_saml_identity WHERE member=?""", (actor["id"], actor["id"])).fetchone():
            return "Your organization manages this team account name and email."
        return ""

    @app.route("/api/team/account-editing", methods=("GET", "PUT"))
    def team_account_editing():
        secure = secure_site(origin)
        same_origin(secure)
        body = mutation(secure) if request.method == "PUT" else None
        with tx() as con:
            actor = member(con, secure)
            reason = account_editing(con, actor)
            if body is not None:
                if reason:
                    abort(403, reason)
                name = body.get("name")
                if not isinstance(name, str) or not 1 <= len(name.strip()) <= 120 or any(ord(c) < 32 for c in name):
                    abort(400, "Enter a display name.")
                if name.strip() != actor["name"]:
                    con.execute("UPDATE team_member SET name=? WHERE id=?", (name.strip(), actor["id"]))
                    note(con, actor_id(actor), "team_account_name_changed", actor["id"])
                    actor = dict(actor) | {"name": name.strip()}
            return private(dict(name=actor["name"], email=actor["email"], reason=reason,
                                can_change_email=not reason and bool(address_change.config)))

    @app.route("/api/team/account-editing/email", methods=("POST", "PUT"))
    def team_account_address():
        secure = secure_site(origin)
        body = mutation(secure)
        with tx() as con:
            actor = member(con, secure)
            limit(con, "change-team-email-" + request.method, actor["id"])
        with tx() as con:
            actor = member(con, secure)
            if reason := account_editing(con, actor):
                abort(403, reason)
            address = email_key(body.get("email"))
            if address == actor["email"] or con.execute(
                "SELECT 1 FROM team_member WHERE email=? AND removed IS NULL", (address,),
            ).fetchone():
                abort(409, "Choose a different, available email address.")
            credentials = dict(security_account(con, secure)) | {"role": actor["role"]}
            if not team_saml.allows_password(con, credentials) or not check_password_hash(
                credentials["password_hash"] or dummy, password(body),
            ):
                abort(403, "Confirm your current team account password.")
            proposed = dict(actor) | {"email": address}
            if team_saml.forces_saml(team_saml.configured(con)[1], proposed):
                abort(403, "Your organization manages the proposed email domain.")
            if request.method == "POST":
                if not address_change.config:
                    abort(503, "The operator has not configured account email delivery.")
                revision, code = address_change.prepare(con, proposed)
            else:
                address_change.confirm(con, proposed, body.get("code"))
                address_change.forget(con, actor["id"])
                email_security.forget(con, actor["id"])
                con.execute("INSERT INTO account_verified_email VALUES('team',?,?,?)",
                            (actor["id"], address, time.time()))
                con.execute("DELETE FROM account_email_factor_challenge WHERE scope='team' AND account=?", (actor["id"],))
                con.execute("UPDATE team_member SET email=? WHERE id=?", (address, actor["id"]))
                note(con, actor_id(actor), "team_account_email_changed", actor["id"])
                token = rotate_security_session(con, actor["id"], secure)
        if request.method == "POST":
            address_change.deliver(tx, proposed, revision, code)
            return private(dict(sent=True), 202)
        return session_response(dict(id=actor["id"], name=actor["name"], email=address, role=actor["role"]), secure, token)

    @app.route("/api/team/session", methods=("POST", "DELETE"))
    def team_session():
        secure = secure_site(origin)
        body = mutation(secure)
        if request.method == "DELETE":
            with tx() as con:
                con.execute("DELETE FROM team_session WHERE token_hash=?", (workspace_session("team", secure),))
            return session_response("", secure, status=204)
        email, entered = email_key(body.get("email")), password(body)
        with tx() as con:
            limit(con, "sign-in", email)
            row = con.execute("""SELECT id,password_hash FROM team_member m
                WHERE email=? AND removed IS NULL AND NOT EXISTS(
                    SELECT 1 FROM team_member_suspension sp WHERE sp.member=m.id)""",
                              (email,)).fetchone()
        if not check_password_hash(row["password_hash"] if row and row["password_hash"] else dummy, entered) or row is None:
            abort(401, "The email or password did not match an active team member.")
        with tx() as con:
            logged_in = con.execute(f"""SELECT m.id,m.email,m.name,{team_group_roles.EFFECTIVE_ROLE} AS role FROM team_member m
                WHERE m.id=? AND m.email=? AND m.password_hash=? AND m.removed IS NULL
                AND NOT EXISTS(SELECT 1 FROM team_member_suspension sp WHERE sp.member=m.id)""",
                (row["id"], email, row["password_hash"])).fetchone()
            if logged_in is None:
                abort(401, "The email or password did not match an active team member.")
            factor_actor = dict(logged_in, password_hash=row["password_hash"])
            if not team_saml.allows_password(con, factor_actor):
                abort(403, "Use your organization's single sign-on for this account.")
            needs_mail, prepared = email_factor.check(con, factor_actor, body)
            if not needs_mail:
                token = team_sessions.issue(con, row["id"], secure)
        if needs_mail:
            return email_factor.deliver(tx, factor_actor, prepared)
        return session_response(dict(logged_in), secure, token)

    @app.post("/api/team/join")
    def team_join():
        secure = secure_site(origin)
        body = mutation(secure)
        invite = body.get("invitation")
        name = body.get("name")
        if not isinstance(invite, str) or not TOKEN.fullmatch(invite):
            abort(400, "Open the team invitation again.")
        if not isinstance(name, str) or not 1 <= len(name.strip()) <= 120 or any(ord(c) < 32 for c in name):
            abort(400, "Enter a display name.")
        name, entered = name.strip(), password(body, new=True)
        invite_hash = token_hash(invite)
        with tx() as con:
            limit(con, "join")
            pending = con.execute("SELECT 1 FROM team_invitation WHERE token_hash=? AND expires>?",
                                  (invite_hash, time.time())).fetchone()
        if not pending:
            abort(404, "This invitation has expired or is no longer available.")
        encoded = generate_password_hash(entered)
        uid = str(uuid.uuid4())
        with tx() as con:
            pending = con.execute("SELECT id,email,role FROM team_invitation WHERE token_hash=? AND expires>?",
                                  (invite_hash, time.time())).fetchone()
            if not pending:
                abort(404, "This invitation has expired or is no longer available.")
            if con.execute("SELECT 1 FROM team_member WHERE email=? AND removed IS NULL", (pending["email"],)).fetchone():
                abort(409, "This email already has an active team membership.")
            con.execute("INSERT INTO team_member VALUES(?,?,?,?,?,?,NULL)",
                        (uid, pending["email"], name, pending["role"], encoded, time.time()))
            con.execute("DELETE FROM team_invitation WHERE id=?", (pending["id"],))
            note(con, "team:" + uid, "joined", uid, pending["role"])
            token = None if team_saml.forces_saml(team_saml.configured(con)[1], pending) else team_sessions.issue(con, uid, secure)
        return session_response(dict(id=uid, email=pending["email"], name=name, role=pending["role"]), secure, token, 201)

    @app.get("/api/team/members")
    def team_members():
        with tx() as con:
            actor = manager(con)
            members, invitations = roster(con)
            owner = ownership(con, actor)
        return private(dict(members=members, invitations=invitations, ownership=owner))

    @app.post("/api/team/vimeo-roster")
    def vimeo_roster():
        request.max_content_length = 4 * 1024 * 1024
        secure = secure_site(origin)
        body = mutation(secure)
        with tx() as con:
            manager(con)
            members, invitations = roster(con)
        try:
            result = vimeo_team_roster.preview(body.get("csv"), body.get("workspace", ""), members, invitations)
        except ValueError as error:
            abort(422, str(error))
        return private(result)

    @app.get("/api/team/roster.csv")
    def roster_csv():
        with tx() as con:
            actor = manager(con)
            members, invitations = roster(con)
            note(con, actor, "roster_exported", "roster", f"{len(members)} members, {len(invitations)} invitations")
        output = StringIO()
        writer = csv.writer(output)
        writer.writerow(("Email", "Name", "Role", "Date added (UTC)", "Status"))
        for row in members:
            joined = datetime.fromtimestamp(row["joined"], timezone.utc).isoformat()
            writer.writerow((spreadsheet_cell(row["email"]), spreadsheet_cell(row["name"]), row["effective_role"],
                             joined, "Removed" if row["removed"] is not None else "Accepted"))
        now = time.time()
        for row in invitations:
            invited = datetime.fromtimestamp(row["expires"] - INVITE_SECONDS, timezone.utc).isoformat()
            writer.writerow((spreadsheet_cell(row["email"]), "", row["role"], invited,
                             "Pending" if row["expires"] > now else "Expired"))
        return private(Response(output.getvalue(), mimetype="text/csv", headers={
            "Content-Disposition": "attachment; filename=cueporch-team-roster.csv",
        }))

    @app.put("/api/team/owner/<uuid:account>")
    def set_team_owner(account):
        body = mutation(secure_site(origin))
        uid = str(account)
        with tx() as con:
            actor = manager(con)
            owner = ownership(con, actor)
            if not owner["can_transfer"]:
                abort(403, "Ownership can be changed by the Owner or the installation credential.")
            current_owner = owner["owner"]
            if "previous" not in body or body["previous"] != current_owner:
                abort(409, "The owner changed. Reload the roster before assigning ownership.")
            if member_role(con, uid) == "owner":
                return private("", 204)
            if not con.execute("SELECT password_hash FROM team_member WHERE id=?", (uid,)).fetchone()["password_hash"]:
                abort(409, "Choose a member who can recover the workspace with a local account.")
            if current_owner:
                con.execute("UPDATE team_member SET role='admin' WHERE id=?", (current_owner,))
                team_group_roles.set_direct_role(con, current_owner, True)
            con.execute("UPDATE team_member SET role='owner' WHERE id=?", (uid,))
            note(con, actor, "owner_changed", uid, current_owner)
        return private("", 204)

    @app.post("/api/team/invitations")
    def team_invite():
        secure = secure_site(origin)
        body = mutation(secure)
        email, role = email_key(body.get("email")), role_from(body)
        send_email, message = body.get("send_email", False), body.get("message", "")
        if not isinstance(send_email, bool):
            abort(400, "Choose whether to email the invitation.")
        if not isinstance(message, str) or len(message) > 1000:
            abort(400, "Use at most 1000 characters for the invitation message.")
        uid = str(uuid.uuid4())
        token = reminders.invitation_token(reminder_key, uid) if send_email else secrets.token_urlsafe(32)
        with tx() as con:
            actor = manager(con)
            if body.get("only_if_unlisted") is True:
                existing_member = con.execute("SELECT 1 FROM team_member WHERE email=?", (email,)).fetchone()
                existing_invite = con.execute("SELECT 1 FROM team_invitation WHERE email=?", (email,)).fetchone()
                if existing_member or existing_invite:
                    abort(409, "Refresh the roster comparison before inviting this member.")
            if send_email and not invitation_mail:
                abort(409, "Invitation email needs a configured relay and a public HTTPS address.")
            if con.execute("SELECT 1 FROM team_member WHERE email=? AND removed IS NULL", (email,)).fetchone():
                abort(409, "This email already has an active team membership.")
            con.execute("""INSERT INTO team_invitation(id,email,role,token_hash,expires,email_reminders)
                VALUES(?,?,?,?,?,?) ON CONFLICT(email) DO UPDATE SET id=excluded.id,role=excluded.role,
                token_hash=excluded.token_hash,expires=excluded.expires,email_reminders=excluded.email_reminders,
                auto_reminder_attempted=0,reminder_attempted_at=NULL""",
                (uid, email, role, token_hash(token), time.time() + INVITE_SECONDS, send_email))
            note(con, actor, "invited", uid, role)
        path = url_for("team_join_page") + "#" + token
        url = origin + path if origin.startswith("https://") else None
        delivery = email_invitation(invitation_mail, email, url, message.strip()) if send_email else None
        return private(dict(id=uid, path=path, url=url, delivery=delivery), 201)

    @app.get("/api/team/invitation-reminders")
    def team_invitation_reminder_settings():
        with tx() as con:
            manager(con)
            enabled = reminders.enabled(con)
            eligible = [row["id"] for row in con.execute("""SELECT id FROM team_invitation
                WHERE email_reminders=1 AND expires>?""", (reminders.time(),))]
        return private(dict(enabled=enabled, eligible=eligible))

    @app.put("/api/team/invitation-reminders")
    def team_invitation_reminder_policy():
        body = mutation(secure_site(origin))
        enabled = body.get("enabled")
        if not isinstance(enabled, bool):
            abort(400, "Choose whether to send automatic invitation reminders.")
        with tx() as con:
            actor = manager(con)
            if not ownership(con, actor)["can_transfer"]:
                abort(403, "Only the workspace Owner or installation operator can manage automatic reminders.")
            if enabled and not invitation_mail:
                abort(409, "Invitation reminders need a configured relay and a public HTTPS address.")
            reminders.set_enabled(con, enabled)
        return private(dict(auto_reminders=enabled))

    @app.post("/api/team/invitations/<uuid:invitation>/reminder")
    def team_invitation_reminder(invitation):
        mutation(secure_site(origin))
        with tx() as con:
            actor = manager(con)
            if not invitation_mail:
                abort(409, "Invitation reminders need a configured relay and a public HTTPS address.")
            now = reminders.time()
            row = con.execute("""SELECT id,email,token_hash,email_reminders,reminder_attempted_at
                FROM team_invitation WHERE id=? AND expires>?""", (str(invitation), now)).fetchone()
            if not row:
                abort(404, "This invitation is no longer pending.")
            token = reminders.original_token(reminder_key, row) if row["email_reminders"] else None
            if token is None:
                abort(409, "The original link is unavailable for email reminders. Use an email replacement link to start a new invitation.")
            if row["reminder_attempted_at"] is not None and row["reminder_attempted_at"] > now - reminders.COOLDOWN:
                abort(429, "Wait a minute between invitation reminders.")
            con.execute("UPDATE team_invitation SET reminder_attempted_at=? WHERE id=?", (now, row["id"]))
            note(con, actor, "invitation_reminder_requested", row["id"])
        delivered = reminders.send(invitation_mail, origin, row["email"], token)
        return private(dict(delivery="accepted" if delivered else "failed"))

    @app.delete("/api/team/invitations/<uuid:invitation>")
    def team_cancel_invitation(invitation):
        mutation(secure_site(origin))
        uid = str(invitation)
        with tx() as con:
            actor = manager(con)
            if not con.execute("DELETE FROM team_invitation WHERE id=?", (uid,)).rowcount:
                abort(404, "This invitation is no longer pending.")
            note(con, actor, "invitation_canceled", uid)
        return private("", 204)

    @app.route("/api/team/members/<uuid:account>", methods=("PUT", "DELETE"))
    def team_manage_member(account):
        body = mutation(secure_site(origin))
        uid = str(account)
        with tx() as con:
            actor = manager(con)
            previous = member_role(con, uid)
            if previous == "owner":
                abort(409, "Transfer ownership before changing this member's role or removing access.")
            if request.method == "DELETE":
                remove_account(con, uid)
                note(con, actor, "removed", uid, previous)
            else:
                role = role_from(body)
                direct = body.get("role_override")
                if "role_override" in body and not isinstance(direct, bool):
                    abort(400, "Choose whether this member's direct role overrides group defaults.")
                if role != previous:
                    con.execute("UPDATE team_member SET role=? WHERE id=?", (role, uid))
                    note(con, actor, "role_changed", uid, previous + " → " + role)
                if direct is not None or role != previous:
                    team_group_roles.set_direct_role(con, uid, direct is not False)
                    note(con, actor, "role_source_changed", uid, "direct" if direct is not False else "group")
        return private("", 204)

    @app.route("/api/team/members/<uuid:account>/retained-library", methods=("GET", "POST"))
    def team_retained_library(account):
        secure = secure_site(origin)
        same_origin(secure)
        if request.method == "POST":
            mutation(secure)
        uid = str(account)
        with tx() as con:
            actor = manager(con)
            former = con.execute("SELECT name FROM team_member WHERE id=? AND removed IS NOT NULL", (uid,)).fetchone()
            if not former:
                abort(404, "Choose a member whose access has been removed.")
            folders = {row["id"]: row["title"] for row in visible_folders(con)}
            owned = dict(con.execute("""SELECT o.work,p.folder FROM team_owned_work o
                LEFT JOIN library_placement p ON p.work=o.work WHERE o.member=?""", (uid,)))
            works = []
            for work in read_works():
                work_id = work["id"]
                if work_id not in owned or not grant_available(con, work_id):
                    continue
                folder = owned[work_id]
                if folder is not None and folder not in folders:
                    continue
                visibility = current_settings(con, work_id)["visibility"]
                works.append(dict(id=work_id, title=title_for(con, work), folder=folders.get(folder),
                                  collectable=folder is None and visibility == "private"
                                  and editable(work) and work["publication"] == "private"
                                  and not protected_route(con, work_id)))
            count = 0
            if request.method == "POST":
                unfiled = [work for work in works if work["collectable"]]
                if unfiled:
                    folder_id, name = uuid.uuid4().hex, ("Retained · " + former["name"])[:32]
                    con.execute("INSERT INTO library_folder VALUES(?,NULL,?,?)", (folder_id, name, "#556677"))
                    con.executemany("""INSERT INTO library_placement VALUES(?,?)
                        ON CONFLICT(work) DO UPDATE SET folder=excluded.folder WHERE library_placement.folder IS NULL""",
                        [(work["id"], folder_id) for work in unfiled])
                    for work in unfiled:
                        work.update(folder=name, collectable=False)
                    count = len(unfiled)
                    note(con, actor, "retained_library_collected", uid, str(count))
            return private(dict(works=sorted(works, key=lambda work: work["title"].casefold()), collected=count))

    @app.get("/api/team/media-activity.csv")
    def media_activity_csv():
        cutoff = time.time() - 30 * 86400
        output = StringIO()
        writer = csv.writer(output)
        writer.writerow(("Date (UTC)", "Operation", "Video or event ID", "Status", "Approval", "Action ID",
                         "Actor", "Detail"))
        operations = sorted(MEDIA_OPERATIONS)
        placeholders = ",".join("?" for _ in operations)
        with tx() as con:
            actor = manager(con)
            for row in con.execute(f"""SELECT id,step,status,decision,created,
                    coalesce(json_extract(payload,'$.work'),json_extract(payload,'$.event'),'') AS resource,
                    '' AS actor,'' AS detail FROM action WHERE created>=?
                    UNION ALL
                    SELECT 'audit-'||sequence,action,
                           CASE WHEN action LIKE '%_requested' THEN 'requested' ELSE 'recorded' END,
                           '',at,subject,actor,coalesce(detail,'')
                    FROM team_membership_event WHERE at>=? AND action IN ({placeholders})
                    ORDER BY created DESC,id""", (cutoff, cutoff, *operations)):
                writer.writerow((datetime.fromtimestamp(row["created"], timezone.utc).isoformat(), row["step"],
                                 spreadsheet_cell(str(row["resource"])), row["status"], row["decision"] or "",
                                 spreadsheet_cell(row["id"]), spreadsheet_cell(row["actor"]),
                                 spreadsheet_cell(row["detail"])))
            note(con, actor, "media_activity_exported", "media", "Last 30 days")
        return private(Response(output.getvalue(), mimetype="text/csv", headers={
            "Content-Disposition": "attachment; filename=cueporch-media-activity.csv",
        }))

    @app.get("/api/team/audit")
    def team_audit():
        with tx() as con:
            manager(con)
            rows = [dict(row) for row in con.execute("SELECT * FROM team_membership_event ORDER BY sequence DESC LIMIT 200")]
        return private(dict(events=rows))

    @app.get("/api/team/groups")
    def team_groups():
        with tx() as con:
            manager(con)
            members = [dict(row) for row in con.execute(f"""SELECT id,name,email FROM team_member m
                WHERE {active_member_condition('m')} ORDER BY name COLLATE NOCASE,email""")]
            folders = [dict(row) for row in visible_folders(con)]
            groups = {row["id"]: dict(row, managed=bool(row["managed"]), workspace_managed=bool(row["workspace_managed"]),
                                      members=[], folders=[], comment_folders=[], edit_folders=[], manage_folders=[],
                                      folder_capabilities={}) for row in con.execute(
                """SELECT g.id,g.name,g.revision,defaults.role AS default_role,
                           (scim.team_group IS NOT NULL OR saml.team_group IS NOT NULL OR grant.team_group IS NOT NULL) AS managed,
                           grant.team_group IS NOT NULL AS workspace_managed
                    FROM team_group g LEFT JOIN team_scim_group scim ON scim.team_group=g.id
                    LEFT JOIN team_saml_group saml ON saml.team_group=g.id
                    LEFT JOIN team_workspace_group_grant grant ON grant.team_group=g.id
                    LEFT JOIN team_group_role defaults ON defaults.team_group=g.id ORDER BY g.name COLLATE NOCASE""")}
            for group_id, member_id in con.execute("SELECT team_group,member FROM team_group_member"):
                if group_id in groups:
                    groups[group_id]["members"].append(member_id)
            available = {folder["id"] for folder in folders}
            for group_id, folder_id, name, permission, can_manage, can_comment, raw_caps in con.execute("""SELECT g.team_group,g.folder,f.name,g.permission,g.can_manage,g.can_comment,g.capabilities
                FROM team_group_folder g JOIN library_folder f ON f.id=g.folder"""):
                if group_id in groups:
                    grants = _grant_capabilities(permission, can_comment, can_manage, raw_caps, folder=True)
                    groups[group_id]["folder_capabilities"][folder_id] = [
                        item for item in CAPABILITIES if item in grants]
                    groups[group_id]["folders"].append(folder_id)
                    if can_manage:
                        groups[group_id]["manage_folders"].append(folder_id)
                    elif permission == "edit":
                        groups[group_id]["edit_folders"].append(folder_id)
                    elif can_comment:
                        groups[group_id]["comment_folders"].append(folder_id)
                    if folder_id not in available:
                        groups[group_id].setdefault("unavailable_folders", []).append(
                            dict(id=folder_id, title=f"{name} (unavailable)"))
        return private(dict(groups=list(groups.values()), members=members, folders=folders))

    @app.post("/api/team/groups")
    @app.route("/api/team/groups/<uuid:group>", methods=("PUT", "DELETE"))
    def save_team_group(group=None):
        body = mutation(secure_site(origin))
        uid = str(group or uuid.uuid4())
        with tx() as con:
            actor = manager(con)
            managed = False
            identity_managed = False
            if group:
                current = con.execute("SELECT name,revision FROM team_group WHERE id=?", (uid,)).fetchone()
                if current is None:
                    abort(404)
                if body.get("revision") != current["revision"]:
                    abort(409, "This group changed. Reload it before saving.")
                identity_managed = con.execute("""SELECT 1 FROM team_scim_group WHERE team_group=?
                    UNION ALL SELECT 1 FROM team_saml_group WHERE team_group=?""", (uid, uid)).fetchone() is not None
                managed = identity_managed or con.execute("SELECT 1 FROM team_workspace_group_grant WHERE team_group=?", (uid,)).fetchone() is not None
            if request.method == "DELETE":
                if managed:
                    abort(409, "Remove the group from the identity provider or revoke its workspace group grant first.")
                delete_group(con, uid)
                note(con, actor, "group_removed", uid, current["name"])
                return private("", 204)
            name = body.get("name")
            if identity_managed:
                name = current["name"]
            elif not isinstance(name, str) or not 1 <= len(name.strip()) <= 64:
                abort(400, "Enter a group name of up to 64 characters.")
            name = name.strip()
            if con.execute("SELECT 1 FROM team_group WHERE name=? COLLATE NOCASE AND id<>?", (name, uid)).fetchone():
                abort(409, "A group already has this name.")
            members = [] if managed else group_selection(body.get("members"), {row[0] for row in con.execute(
                f"SELECT id FROM team_member m WHERE {active_member_condition('m')}")}, "members")
            available = {row["id"] for row in visible_folders(con)}
            existing = {row[0] for row in con.execute("""SELECT g.folder FROM team_group_folder g
                JOIN library_folder f ON f.id=g.folder WHERE g.team_group=?""", (uid,))}
            folders = group_selection(body.get("folders"), available | existing, "folders")
            commenters = group_selection(body.get("comment_folders", []), folders, "folders with comment access")
            editors = group_selection(body.get("edit_folders", []), folders, "folders with edit access")
            managers = group_selection(body.get("manage_folders", []), folders, "folders with manage access")
            explicit_caps = body.get("folder_capabilities")
            normalized_caps = {}
            if explicit_caps is not None:
                if not isinstance(explicit_caps, dict) or any(not isinstance(key, str) for key in explicit_caps):
                    abort(400, "Choose the available folder capabilities.")
                if set(explicit_caps) - folders:
                    abort(409, "Reload the group. Some folders are unavailable.")
                for folder in folders:
                    if folder in explicit_caps:
                        normalized_caps[folder] = capabilities_from(
                            {"capabilities": explicit_caps[folder]}, folder=True)
            default_role = body.get("default_role")
            if default_role is not None and default_role not in team_group_roles.ROLES:
                abort(400, "Choose a valid group role.")
            revision = uuid.uuid4().hex
            con.execute("""INSERT INTO team_group VALUES(?,?,?) ON CONFLICT(id) DO UPDATE SET
                name=excluded.name,revision=excluded.revision""", (uid, name, revision))
            if not managed:
                con.execute("DELETE FROM team_group_member WHERE team_group=?", (uid,))
                con.executemany("INSERT INTO team_group_member VALUES(?,?)", [(uid, member) for member in members])
            commenters -= editors | managers
            con.execute("DELETE FROM team_group_folder WHERE team_group=?", (uid,))
            folder_rows = []
            for folder in folders:
                if folder in normalized_caps:
                    capabilities = set(normalized_caps[folder])
                elif folder in managers:
                    capabilities = set(CAPABILITIES)
                elif folder in editors:
                    capabilities = set(LEGACY_EDIT_CAPABILITIES)
                elif folder in commenters:
                    capabilities = {"comment"}
                else:
                    capabilities = set()
                permission, can_manage, can_comment = _legacy_columns(capabilities, folder=True)
                folder_rows.append((uid, folder, permission, can_manage, can_comment,
                                    json.dumps([item for item in CAPABILITIES if item in capabilities])))
            con.executemany("""INSERT INTO team_group_folder(
                team_group,folder,permission,can_manage,can_comment,capabilities)
                VALUES(?,?,?,?,?,?)""", folder_rows)
            if "default_role" in body:
                previous_role = con.execute("SELECT role FROM team_group_role WHERE team_group=?", (uid,)).fetchone()
                if default_role:
                    con.execute("INSERT OR REPLACE INTO team_group_role VALUES(?,?)", (uid, default_role))
                else:
                    con.execute("DELETE FROM team_group_role WHERE team_group=?", (uid,))
                if default_role != (previous_role["role"] if previous_role else None):
                    note(con, actor, "group_role_changed", uid, default_role or "member roles")
            note(con, actor, "group_updated" if group else "group_created", uid, name)
        return private(dict(id=uid, revision=revision), 200 if group else 201)

    @app.get("/api/team/members/<uuid:account>/works")
    def team_share_options(account):
        uid = str(account)
        with tx() as con:
            manager(con)
            member_role(con, uid)
            shared = dict(con.execute("""SELECT work,CASE WHEN permission='edit' THEN 'edit'
                WHEN can_comment THEN 'comment' ELSE permission END
                FROM team_work_grant WHERE member=?""", (uid,)))
            work_capabilities_map = {
                work_id: [item for item in WORK_CAPABILITIES
                          if item in _grant_capabilities(permission, can_comment, 0, raw, folder=False)]
                for work_id, permission, can_comment, raw in con.execute(
                    "SELECT work,permission,can_comment,capabilities FROM team_work_grant WHERE member=?", (uid,))
            }
            rows = [dict(id=work_id, title=title_for(con, work), shared=work_id in shared,
                         permission=shared.get(work_id), capabilities=work_capabilities_map.get(work_id, []))
                    for work_id, work in eligible_works(con).items()]
            folders_shared = dict(con.execute("""SELECT folder,CASE WHEN can_manage THEN 'manage'
                WHEN permission='edit' THEN 'edit'
                WHEN can_comment THEN 'comment' ELSE permission END FROM team_folder_grant WHERE member=?""", (uid,)))
            folder_capabilities_map = {
                folder_id: [item for item in CAPABILITIES
                            if item in _grant_capabilities(permission, can_comment, can_manage, raw, folder=True)]
                for folder_id, permission, can_comment, can_manage, raw in con.execute(
                    """SELECT folder,permission,can_comment,can_manage,capabilities
                       FROM team_folder_grant WHERE member=?""", (uid,))
            }
            folders = [dict(row, shared=row["id"] in folders_shared, permission=folders_shared.get(row["id"]),
                            capabilities=folder_capabilities_map.get(row["id"], []))
                       for row in visible_folders(con)]
        return private(dict(works=sorted(rows, key=lambda row: row["title"].casefold()), folders=folders))

    @app.route("/api/team/members/<uuid:account>/folders/<folder>", methods=("PUT", "DELETE"))
    def team_update_folder_sharing(account, folder):
        body = mutation(secure_site(origin))
        uid = str(account)
        with tx() as con:
            actor = manager(con)
            role = effective_role(con, uid) or member_role(con, uid)
            if request.method == "PUT":
                if not any(row["id"] == folder for row in visible_folders(con)):
                    abort(404, "This folder is unavailable for team viewing.")
                explicit = capabilities_from(body, folder=True)
                permission = permission_from(body, folder=True)
                if explicit is None:
                    if permission == "manage" and role not in (*CONTRIBUTORS, *MANAGERS):
                        abort(400, "Only contributors or administrators can manage folders.")
                    if role == "viewer" and permission == "edit":
                        abort(400, "Viewers can only be granted comment access.")
                    if permission == "manage":
                        capabilities = set(CAPABILITIES)
                    elif permission == "edit":
                        capabilities = set(LEGACY_EDIT_CAPABILITIES)
                    elif permission == "comment":
                        capabilities = {"comment"}
                    else:
                        capabilities = set()
                else:
                    capabilities = set(explicit)
                    if role == "viewer" and capabilities - {"comment"}:
                        abort(400, "Viewers can only be granted comment access.")
                    if role == "viewer" and permission == "manage":
                        abort(400, "Only contributors or administrators can manage folders.")
                legacy_permission, can_manage, can_comment = _legacy_columns(capabilities, folder=True)
                stored_caps = json.dumps([item for item in CAPABILITIES if item in capabilities])
                result = con.execute("""INSERT INTO team_folder_grant(
                    member,folder,permission,can_manage,can_comment,capabilities)
                    VALUES(?,?,?,?,?,?) ON CONFLICT(member,folder) DO UPDATE SET
                    permission=excluded.permission,can_manage=excluded.can_manage,
                    can_comment=excluded.can_comment,capabilities=excluded.capabilities
                    WHERE permission<>excluded.permission OR can_manage<>excluded.can_manage
                       OR can_comment<>excluded.can_comment OR capabilities<>excluded.capabilities""",
                    (uid, folder, legacy_permission, can_manage, can_comment, stored_caps))
                event = "folder_shared"
            else:
                result = con.execute("DELETE FROM team_folder_grant WHERE member=? AND folder=?", (uid, folder))
                event = "folder_unshared"
            if result.rowcount:
                note(con, actor, event, uid, folder)
        return private("", 204)

    @app.route("/api/team/members/<uuid:account>/works/<uuid:work>", methods=("PUT", "DELETE"))
    def team_update_sharing(account, work):
        body = mutation(secure_site(origin))
        uid, work_id = str(account), str(work)
        with tx() as con:
            actor = manager(con)
            role = effective_role(con, uid) or member_role(con, uid)
            if request.method == "PUT":
                if work_id not in eligible_works(con, {work_id}):
                    abort(404, "This video is unavailable for team viewing.")
                explicit = capabilities_from(body, folder=False)
                permission = permission_from(body)
                if explicit is None:
                    if role == "viewer" and permission == "edit":
                        abort(400, "Viewers can only be granted comment access.")
                    capabilities = (set(LEGACY_EDIT_CAPABILITIES) if permission == "edit"
                                    else {"comment"} if permission == "comment" else set())
                else:
                    capabilities = set(explicit)
                    if role == "viewer" and capabilities - {"comment"}:
                        abort(400, "Viewers can only be granted comment access.")
                legacy_permission, can_comment = _legacy_columns(capabilities, folder=False)
                stored_caps = json.dumps([item for item in WORK_CAPABILITIES if item in capabilities])
                result = con.execute("""INSERT INTO team_work_grant(
                    member,work,permission,can_comment,capabilities)
                    VALUES(?,?,?,?,?) ON CONFLICT(member,work) DO UPDATE SET
                    permission=excluded.permission,can_comment=excluded.can_comment,
                    capabilities=excluded.capabilities
                    WHERE permission<>excluded.permission OR can_comment<>excluded.can_comment
                       OR capabilities<>excluded.capabilities""",
                    (uid, work_id, legacy_permission, can_comment, stored_caps))
                event = "video_shared"
            else:
                result = con.execute("DELETE FROM team_work_grant WHERE member=? AND work=?", (uid, work_id))
                event = "video_unshared"
            if result.rowcount:
                note(con, actor, event, uid, work_id)
        return private("", 204)

    def access(con, row, work_id=None):
        if row["role"] in MANAGERS:
            selected = {work_id} if work_id else None
        else:
            selected = (shared_ids(con, row["id"]) | inherited_works(con, row["id"])
                        | organization_access.derived_works(root, row["id"]))
            if row["role"] in CONTRIBUTORS:
                selected.update(item[0] for item in con.execute("SELECT work FROM team_owned_work WHERE member=?", (row["id"],)))
            if work_id:
                selected.intersection_update({work_id})
        return eligible_works(con, selected)

    def managed_folders(con, row):
        if row["role"] in MANAGERS:
            return [dict(folder) for folder in visible_folders(con)]
        if row["role"] not in CONTRIBUTORS:
            return []
        granted = {folder["id"] for folder in granted_folders(con, row["id"], "manage")}
        folders = {item["id"]: item for item in library_folders.visible_folders(con) if item["id"] in granted}

        def title(item):
            names = [item["name"]]
            while item["parent"] in folders:
                item = folders[item["parent"]]
                names.append(item["name"])
            return " / ".join(reversed(names))

        return sorted((dict(id=uid, title=title(item)) for uid, item in folders.items()),
                      key=lambda folder: folder["title"].casefold())

    def can_read_analytics(con, row, uid):
        if row["role"] in MANAGERS:
            return True
        if row["role"] not in CONTRIBUTORS:
            return False
        if con.execute("SELECT 1 FROM team_owned_work WHERE member=? AND work=?", (row["id"], uid)).fetchone():
            return True
        placement = con.execute("SELECT folder FROM library_placement WHERE work=?", (uid,)).fetchone()
        return bool(placement and any(folder["id"] == placement["folder"] for folder in managed_folders(con, row)))

    def managed_folder(con, folder, secure):
        row = member(con, secure)
        selected = next((item for item in managed_folders(con, row) if item["id"] == folder), None)
        if not selected:
            abort(404)
        return selected

    @app.post("/api/team/folders/<folder>/subfolders")
    @app.put("/api/team/folders/<folder>/details")
    def save_team_folder(folder):
        secure = secure_site(origin)
        body = mutation(secure)
        with tx() as con:
            managed_folder(con, folder, secure)
            actor = actor_id(member(con, secure))
            if request.method == "POST":
                return private(*library_folders.save(con, body | {"parent": folder}, actor=actor))
            parent = con.execute("SELECT parent FROM library_folder WHERE id=?", (folder,)).fetchone()["parent"]
            return private(*library_folders.save(con, body | {"parent": parent}, folder, actor=actor))

    def managed_placements(con, folders):
        return {work: folder for work, folder in con.execute("SELECT work,folder FROM library_placement")
                if folder in folders}

    @app.put("/api/team/folders/placement")
    @app.post("/api/team/folders/recently-deleted")
    def team_manage_folder_content():
        secure = secure_site(origin)
        body = mutation(secure)
        if request.headers.get("Authorization") != "Bearer " + SESSION_MARKER:
            abort(403)
        with tx() as con:
            actor = member(con, secure)
            folders = {folder["id"] for folder in managed_folders(con, actor)}
            placed = managed_placements(con, folders)
            if request.method == "PUT":
                def authorize_move(_con, works, folder):
                    if folder not in folders or not set(works) <= placed.keys():
                        abort(404)
                library_folders.move(con, body, read_works, action, enforce_sharing,
                                     actor=actor_id(actor), authorize=authorize_move)
                return private("", 204)

            def authorize_delete(con, kind, items):
                if kind == "work":
                    if not set(items) <= placed.keys():
                        abort(404)
                else:
                    target = con.execute("SELECT parent FROM library_folder WHERE id=?", (items[0],)).fetchone()
                    if items[0] not in folders or not target or target["parent"] not in folders:
                        abort(404)
            return private(*library_trash.remove(con, actor_id(actor), body, read_works, authorize=authorize_delete))

    @app.get("/team/folders/<folder>/analytics")
    def team_folder_analytics(folder):
        with tx() as con:
            selected = managed_folder(con, folder, secure_site(origin))
        return private(render_template("analytics_dashboard.html", team_folder=selected["title"],
                                       report_base=url_for("team_folder_catalog", folder=folder).removesuffix("videos")))

    def folder_content(con, folder, secure):
        managed_folder(con, folder, secure)
        descendants = {row[0] for row in con.execute("""WITH RECURSIVE branch(id) AS (
            SELECT ? UNION SELECT f.id FROM library_folder f JOIN branch b ON f.parent=b.id
            WHERE NOT EXISTS (SELECT 1 FROM library_deleted_item d WHERE d.kind='folder' AND d.item=f.id)
            ) SELECT id FROM branch""", (folder,))}
        folders = [dict(item, parent=None) if item["id"] == folder else item
                   for item in library_folders.visible_folders(con) if item["id"] in descendants]
        placed = {work for work, parent in con.execute("SELECT work,folder FROM library_placement")
                  if parent in descendants}
        works = list(eligible_works(con, placed).values())
        return folders, works

    @app.get("/api/team/folders/<folder>/analytics/videos")
    def team_folder_catalog(folder):
        secure = secure_site(origin)
        same_origin(secure)
        with tx() as con:
            folders, works = folder_content(con, folder, secure)
            return private(analytics_reports.report_catalog(con, works, folders))

    @app.post("/api/team/folders/<folder>/analytics/<any(video,date,device,source,region,engagement):kind>-report")
    def team_folder_report(folder, kind):
        secure = secure_site(origin)
        same_origin(secure)
        with tx() as con:
            _, works = folder_content(con, folder, secure)
            scope = set(analytics_reports.catalog(con, works))
            return private(analytics_reports.report_response(con, works, kind, scope=scope))

    def analytics_work(con, uid, secure):
        row = member(con, secure)
        if can_read_analytics(con, row, uid):
            work = access(con, row, uid).get(uid)
            if work:
                return work
        abort(404)

    named_playback = team_analytics.register(
        app, tx, origin, key, manager, member, access, mutation, note, read_works, title_for, spreadsheet_cell,
    )

    @app.get("/api/team/video/<uuid:work>/analytics")
    def team_video_analytics_report(work):
        secure = secure_site(origin)
        same_origin(secure)
        if request.headers.get("Authorization") != "Bearer " + SESSION_MARKER:
            abort(403)
        with tx() as con:
            item = analytics_work(con, str(work), secure)
            return private(library_analytics.report(con, item, title_for(con, item)))

    @app.get("/api/team/library")
    def team_library():
        secure = secure_site(origin)
        same_origin(secure)
        query = request.args.get("q", "").strip()[:120].casefold()
        with tx() as con:
            row = member(con, secure)
            folders = managed_folders(con, row)
            placements = managed_placements(con, {folder["id"] for folder in folders})
            works = []
            for uid, work in access(con, row).items():
                title = title_for(con, work)
                if query in title.casefold():
                    works.append(dict(id=uid, title=title, watch=url_for("team_watch", work=uid), managed_folder=placements.get(uid)))
            workspaces = team_workspaces.linked_workspaces(con, row)
            current_folders = {folder["id"]: folder for folder in con.execute("SELECT id,name,color,parent FROM library_folder")}
            managed_ids = {folder["id"] for folder in folders}
            folders = [dict(folder, name=current_folders[folder["id"]]["name"],
                            can_delete=current_folders[folder["id"]]["parent"] in managed_ids,
                            color=current_folders[folder["id"]]["color"],
                            analytics=url_for("team_folder_analytics", folder=folder["id"]))
                       for folder in folders]
        return private(dict(works=sorted(works, key=lambda item: item["title"].casefold()),
                            workspaces=workspaces, folders=folders))

    @app.get("/team/video/<uuid:work>")
    def team_watch(work):
        secure = secure_site(origin)
        uid = str(work)
        protected_config = protected_cookie = None
        with tx() as con:
            row = member(con, secure)
            item = access(con, row, uid).get(uid)
            if not item:
                abort(404)
            title = title_for(con, item)
            protected_row = library_protected_media.current(con, uid)
            if protected_row:
                if not can_view_region(con, uid, trusted_proxies):
                    return private("", 404)
                protected_cookie = protection.viewer_cookie()
                protected_config = protection.config(protected_row, playback(item)["sha256"],
                                                      workspace_session("team", secure), protected_cookie,
                                                      surface="team")
                if not protected_config:
                    return private(render_template("video_protected_unavailable.html", title=title), 503)
            editable = can_edit(con, row, uid)
            interactive = editable and row["role"] == "contributor_plus"
            analytics = can_read_analytics(con, row, uid)
            telemetry = named_playback(con, item, row)
            version = video_version_key(item)
            comments = (url_for("team_video_comments", work=work, version=version)
                        if can_comment(con, row, uid) else None)
        response = private(render_template("team_watch.html", title=title,
                                       media=url_for("team_video", work=work, version=version),
                                       comments=comments,
                                       details=url_for("team_edit_video", work=work) if editable else None,
                                       interactivity=url_for("team_edit_interactivity", work=work) if interactive else None,
                                       analytics=url_for("team_video_analytics", work=work) if analytics else None,
                                       telemetry=telemetry, protected_config=protected_config))
        if protected_config:
            protection.set_cookie(response, protected_cookie)
        return response

    @app.route("/team/video/<uuid:work>/comments/<version>", methods=("GET", "POST"))
    def team_video_comments(work, version):
        secure = secure_site(origin)
        same_origin(secure)
        request.max_content_length = 16384
        body = mutation(secure) if request.method == "POST" else None
        uid = str(work)
        # Review links use URL-safe tokens, so this namespace cannot collide with one.
        scope = f"team:{uid}"
        with tx() as con:
            row = member(con, secure)
            item = access(con, row, uid).get(uid)
            if not item or not can_comment(con, row, uid) or not can_view_region(con, uid, trusted_proxies):
                return private("", 404)
            if version != video_version_key(item):
                return private("", 409)
            if body is None:
                return private({"comments": review_feedback.get_comments(con, scope, version, True)})
            text = review_feedback.comment_text(body)
            parent, seconds = review_feedback.comment_location(con, scope, version, item, body)
            comment = uuid.uuid4().hex
            review_feedback.insert_comment(con, comment, scope, version, parent, row["name"], text, seconds)
        return private({"id": comment}, 201)

    def team_grant(con, uid, session, _review, secure):
        if not session or session != workspace_session("team", secure):
            abort(404)
        row = current(con, secure)
        item = access(con, row, uid).get(uid) if row else None
        if not item or not can_view_region(con, uid, trusted_proxies):
            abort(404)
        return playback(item)["sha256"], None

    protection.register_delivery(app, "team", team_grant)

    @app.get("/team/video/<uuid:work>/analytics")
    def team_video_analytics(work):
        secure = secure_site(origin)
        with tx() as con:
            analytics_work(con, str(work), secure)
        return private(render_template("video_analytics.html", work=str(work),
                                       team_preview=url_for("team_video", work=work)))

    @app.get("/team/video/<uuid:work>/details")
    def team_edit_video(work):
        secure = secure_site(origin)
        uid = str(work)
        with tx() as con:
            actor = member(con, secure)
            available = eligible_works(con, {uid}).get(uid)
            if not available or not can_edit(con, actor, uid):
                abort(404)
            allowed = sharing_access(con, actor, work=uid)
            mode = current_settings(con, uid)["visibility"]
            privacy_editor = (editable(available) and not protected_route(con, uid)
                              and member_can(con, actor, "publish", work_id=uid)
                              and len(allowed["modes"]) > 1 and mode in allowed["modes"])
        return private(render_template("video_details.html", work=uid, public_url="", team_editor=True,
                                       team_preview=url_for("team_video", work=work), team_privacy=privacy_editor,
                                       team_file_links=allowed["file_links"], team_social=allowed["outbound"]))

    @app.get("/team/video/<uuid:work>/interactivity")
    def team_edit_interactivity(work):
        secure = secure_site(origin)
        uid = str(work)
        with tx() as con:
            row = member(con, secure)
            if (row["role"] != "contributor_plus" or not can_edit(con, row, uid)
                    or uid not in eligible_works(con, {uid})):
                abort(404)
        return private(render_template("video_interactivity.html", work=uid,
                                       team_preview=url_for("team_video", work=work)))

    @app.get("/team/video/<uuid:work>/media")
    def team_video(work):
        secure = secure_site(origin)
        same_origin(secure)
        with tx() as con:
            row = member(con, secure)
            item = access(con, row, str(work)).get(str(work))
            if not item:
                abort(404)
            if library_protected_media.managed(con, str(work)):
                return private("", 404)
            if not can_view_region(con, str(work), trusted_proxies):
                abort(404)
            version = request.args.get("version")
            if version is not None and version != video_version_key(item):
                return private("", 409)
            path = root / "objects" / playback(item)["sha256"]
            if not path.is_file():
                abort(404)
        response = private(send_file(path, mimetype="video/mp4", conditional=True))
        return media_bandwidth.measure(response, tx, str(work))

    @app.route("/api/team/profile/private-mode", methods=("GET", "PUT", "POST"))
    def private_mode():
        secure = secure_site(origin)
        same_origin(secure)
        body = mutation(secure) if request.method in ("PUT", "POST") else None
        session = workspace_session("team", secure)
        with tx() as con:
            actor = member(con, secure)
            uid = actor["id"]
            account = private_mode_account(con, actor)
            confirmation = private_mode_confirmation(con, account, session)
            if body is None:
                return private(creator_private_mode.preview(con, uid) |
                               {"available": confirmation is not None, "confirmation": confirmation})
            enabled, revision = body.get("enabled"), body.get("revision")
            if type(enabled) is not bool or not isinstance(revision, str):
                abort(400, "Review the Private Mode preview before confirming.")
            if request.method == "POST":
                if confirmation != "saml":
                    abort(403, "Use your team password to confirm Private Mode.")
                impact = creator_private_mode.preview(con, uid)
                if impact["revision"] != revision or impact["enabled"] == enabled:
                    abort(409, "The Private Mode preview changed. Review it again before confirming.")
                return start_saml_confirmation(con, (uid, session, enabled, revision))
            if confirmation != "password":
                abort(403, "Use your organization’s sign-in to confirm Private Mode.")
            entered = password(body)
            limit(con, "creator-private-mode", uid)
        if not check_password_hash(account["password_hash"], entered):
            abort(401, "The team password did not match.")
        with tx() as con:
            active = member(con, secure)
            current = private_mode_account(con, active)
            if (active["id"] != uid or not team_saml.allows_password(con, current)
                    or current["password_hash"] != account["password_hash"]):
                abort(403)
            return private(apply_private_mode(con, active, enabled, revision) |
                           {"available": True, "confirmation": "password"})

    team_workspaces.register(app, tx, origin, manager, lambda con: team_saml.require_owner(con, operator_name, ownership), note)
    creator_profiles.register(app, tx, origin, member, mutation, public_listing, entry_payload, read_works,
                              title_for, note, viewing_preferences)
    return authorize_editor, access, can_edit
