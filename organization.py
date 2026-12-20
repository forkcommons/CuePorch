"""Opt-in local organization directory and copied-invitation member roster.

This records one local organization, explicit workspace enrollment, a member
roster and advisory workspace-access requests. A claimed member can set up a
separate organization-scoped local sign-in. That sign-in reads only the
member's own membership; it creates no workspace account, workspace session,
grant or policy. Workspace access is established only by the destination
workspace owner's ordinary invitation and the member's normal workspace
sign-up.
"""

import hashlib
import json
import logging
import os
import re
import secrets
import sqlite3
import time
from contextlib import closing
from urllib.parse import urlsplit
from uuid import UUID, uuid4

from flask import abort, jsonify, make_response, render_template, request
from werkzeug.security import check_password_hash, generate_password_hash

import desktop_workspaces
import network_runtime
from browser_account_security import (
    account_cookie,
    cookie_session,
    json_mutation,
    password,
    private,
    secure_site,
    set_session_cookie,
)
from governance_errors import PolicyIntegrityError


DATABASE = "organization.sqlite"
logger = logging.getLogger(__name__)
NAME_LIMIT = 80
INVITE_SECONDS = 7 * 24 * 60 * 60
SESSION_SECONDS = 8 * 60 * 60
IDLE_SECONDS = 30 * 60
LINK_SECONDS = 30 * 60
TOKEN = re.compile(r"[A-Za-z0-9_-]{43}")
LOGIN = re.compile(r"[a-z0-9][a-z0-9._-]*[a-z0-9]")
MUTATION_HEADER = "X-CuePorch-Organization"
ACCESS_ROLES = ("viewer", "contributor", "contributor_plus")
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


def _policy_corrupt(reason):
    logger.error("Corrupt or unreadable organization policy: %s", reason)
    raise PolicyIntegrityError("The organization sharing policy is unreadable.")


def _policy_document(raw):
    """Read and validate a stored organization policy as rules, scopes and AI caps."""
    import team_ai_policy
    import team_sharing_policy as sharing_policy

    if not isinstance(raw, str):
        _policy_corrupt("policy document is not stored as text")
    try:
        parsed = json.loads(raw)
    except (TypeError, ValueError) as error:
        _policy_corrupt("invalid JSON: %s" % error)
    if not isinstance(parsed, dict):
        _policy_corrupt("policy document is not an object")
    if any(key in parsed for key in ("rules", "scopes", "ai")):
        if parsed.keys() - {"rules", "scopes", "ai"}:
            _policy_corrupt("policy document has unknown fields")
        raw_rules = parsed.get("rules")
        raw_scopes = parsed.get("scopes", {})
        raw_ai = parsed.get("ai", {})
    else:
        raw_rules, raw_scopes, raw_ai = parsed, {}, {}
    rules = sharing_policy._valid_role_rules(raw_rules, require_base=False)
    if rules is None:
        _policy_corrupt("organization rules are invalid")
    scopes = sharing_policy._valid_scopes(raw_scopes)
    if scopes is None or any(sharing_policy.canonical_folder_scope(key) is None for key in scopes):
        _policy_corrupt("organization folder scopes are invalid")
    if raw_ai in (None, {}):
        ai = {}
    else:
        ai = team_ai_policy.validate_stored_organization(raw_ai)
        if ai is None:
            _policy_corrupt("organization AI cap is invalid")
        if (not ai["disabled_features"] and ai["result_limit"] is None
                and ai["viewer_questions"]):
            ai = {}
    return dict(rules=rules, scopes=scopes, ai=ai)


def _validate_organization_rules(rules):
    import team_sharing_policy as sharing_policy

    if (not isinstance(rules, dict) or not rules
            or any(role not in sharing_policy.VALID_ROLES for role in rules)):
        abort(400, "Choose organization sharing rules for the listed team roles.")
    normalized = {role: sharing_policy._validate_rule(value) for role, value in rules.items()}
    checks = (
        ("contributor", "admin", "A Contributor cannot have sharing options that an Administrator lacks."),
        ("contributor_plus", "admin", "A Contributor Plus cannot have sharing options that an Administrator lacks."),
        ("contributor", "contributor_plus", "A Contributor cannot have sharing options that a Contributor Plus lacks."),
        ("viewer", "contributor", "A Viewer cannot have sharing options that a Contributor lacks."),
        ("viewer", "contributor_plus", "A Viewer cannot have sharing options that a Contributor Plus lacks."),
        ("viewer", "admin", "A Viewer cannot have sharing options that an Administrator lacks."),
    )
    for lower, upper, message in checks:
        if lower in normalized and upper in normalized:
            sharing_policy._hierarchy_error(normalized[lower], normalized[upper], message)
    return normalized


def _validate_organization_scopes(scopes, con=None):
    import team_sharing_policy as sharing_policy

    if scopes is None:
        return {}
    return sharing_policy.validate_organization_scopes(scopes, con)


def _validate_organization_ai(ai):
    import team_ai_policy

    normalized = team_ai_policy.validate_organization(ai)
    if not normalized["disabled_features"] and normalized["result_limit"] is None \
            and normalized["viewer_questions"]:
        return {}
    return normalized


def _serialize_organization_policy(rules, scopes, ai):
    if scopes or ai:
        return json.dumps(dict(rules=rules, scopes=scopes, ai=ai))
    return json.dumps(rules)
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
 login TEXT NOT NULL DEFAULT '',
 password_hash TEXT NOT NULL DEFAULT '',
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
 purpose TEXT NOT NULL DEFAULT 'claim' CHECK(purpose IN ('claim','credential')),
 reset INTEGER NOT NULL DEFAULT 0,
 UNIQUE(organization,member)
);
CREATE TABLE IF NOT EXISTS organization_session(
 token_hash TEXT PRIMARY KEY,
 member TEXT NOT NULL REFERENCES organization_member(id) ON DELETE CASCADE,
 expires REAL NOT NULL,
 last_active REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS organization_session_member
 ON organization_session(member);
CREATE INDEX IF NOT EXISTS organization_session_expiry
 ON organization_session(expires);
CREATE TABLE IF NOT EXISTS organization_auth_attempt(
 bucket TEXT PRIMARY KEY,
 expires REAL NOT NULL,
 attempts INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS organization_auth_attempt_expiry
 ON organization_auth_attempt(expires);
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
CREATE TABLE IF NOT EXISTS organization_access(
 id TEXT PRIMARY KEY,
 organization TEXT NOT NULL REFERENCES organization(id) ON DELETE CASCADE,
 workspace TEXT NOT NULL,
 member TEXT NOT NULL REFERENCES organization_member(id) ON DELETE CASCADE,
 role TEXT NOT NULL CHECK(role IN ('viewer','contributor','contributor_plus')),
 state TEXT NOT NULL CHECK(state IN ('proposed','invited','declined','canceled')),
 invitation TEXT,
 proposed_by TEXT NOT NULL,
 decided_by TEXT,
 created REAL NOT NULL,
 decided REAL,
 revision TEXT NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS organization_access_current
 ON organization_access(organization, workspace, member)
 WHERE state='proposed';
CREATE INDEX IF NOT EXISTS organization_access_workspace
 ON organization_access(organization, workspace, state);
CREATE TABLE IF NOT EXISTS organization_link(
 id TEXT PRIMARY KEY,
 organization TEXT NOT NULL REFERENCES organization(id) ON DELETE CASCADE,
 member TEXT NOT NULL REFERENCES organization_member(id) ON DELETE CASCADE,
 workspace TEXT NOT NULL,
 team_account TEXT NOT NULL,
 state TEXT NOT NULL CHECK(state IN (
   'proposed','active','declined','canceled','expired','unlinked','revoked')),
 workspace_revision TEXT NOT NULL,
 requested REAL NOT NULL,
 expires REAL NOT NULL,
 decided REAL,
 decided_by TEXT NOT NULL DEFAULT '',
 revision TEXT NOT NULL,
 revocation_cause TEXT NOT NULL DEFAULT ''
);
CREATE UNIQUE INDEX IF NOT EXISTS organization_link_open
 ON organization_link(organization, member, workspace)
 WHERE state IN ('proposed','active');
CREATE UNIQUE INDEX IF NOT EXISTS organization_link_account
 ON organization_link(organization, workspace, team_account)
 WHERE state='active';
CREATE INDEX IF NOT EXISTS organization_link_workspace
 ON organization_link(organization, workspace, state);
CREATE INDEX IF NOT EXISTS organization_link_member
 ON organization_link(organization, member, state);
CREATE TABLE IF NOT EXISTS organization_propagation(
 id TEXT PRIMARY KEY,
 organization TEXT NOT NULL REFERENCES organization(id) ON DELETE CASCADE,
 member TEXT NOT NULL,
 action TEXT NOT NULL CHECK(action IN ('suspend','reactivate','remove')),
 actor TEXT NOT NULL,
 state TEXT NOT NULL CHECK(state IN ('pending','partial','completed','superseded')),
 created REAL NOT NULL,
 updated REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS organization_propagation_member
 ON organization_propagation(organization,member,action,created);
CREATE TABLE IF NOT EXISTS organization_propagation_target(
 intent TEXT NOT NULL REFERENCES organization_propagation(id) ON DELETE CASCADE,
 position INTEGER NOT NULL,
 workspace TEXT NOT NULL,
 workspace_name TEXT NOT NULL,
 account TEXT NOT NULL,
 status TEXT NOT NULL CHECK(status IN ('pending','updated','skipped','failed')),
 reason TEXT NOT NULL DEFAULT '',
 retryable INTEGER NOT NULL DEFAULT 0 CHECK(retryable IN (0,1)),
 outcome_revision INTEGER NOT NULL DEFAULT 1,
 audited_revision INTEGER NOT NULL DEFAULT 0,
 updated REAL NOT NULL,
 PRIMARY KEY(intent,workspace,account)
);
CREATE INDEX IF NOT EXISTS organization_propagation_target_intent
 ON organization_propagation_target(intent,position);
CREATE TABLE IF NOT EXISTS organization_audit_outbox(
 id TEXT PRIMARY KEY,
 organization TEXT NOT NULL REFERENCES organization(id) ON DELETE CASCADE,
 actor TEXT NOT NULL,
 action TEXT NOT NULL,
 workspace TEXT,
 detail TEXT NOT NULL DEFAULT '',
 dedupe_key TEXT NOT NULL DEFAULT '',
 created REAL NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS organization_audit_outbox_dedupe
 ON organization_audit_outbox(dedupe_key) WHERE dedupe_key<>'';
"""


def _database(root):
    return root / DATABASE


def _organization_root(collection):
    """The directory holding organization.sqlite for a workspace directory."""
    home = collection.resolve().parent
    return home.parent.parent if desktop_workspaces.nested(home) else home


def _claim_pages_available(root, workspace):
    """Whether the copied claim pages have the databases they serve from.

    The organization identity page and the account-link pages read the
    organization database and the anchored workspace database, and they answer
    404 until both exist. Navigation offers the destination only while this
    read-only check holds, so it never advertises a page that cannot serve.
    """
    return _database(root).is_file() and (workspace / "institution.sqlite").is_file()


def _connect(root):
    con = sqlite3.connect(_database(root), timeout=30)
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA foreign_keys=ON")
    con.executescript(SCHEMA)
    _migrate(con)
    return con


def _migrate(con):
    """Add the local sign-in columns without rewriting existing roster rows."""
    member_columns = {
        row[1] for row in con.execute("PRAGMA table_info(organization_member)")
    }
    if "login" not in member_columns:
        con.execute(
            "ALTER TABLE organization_member ADD COLUMN login TEXT NOT NULL DEFAULT ''"
        )
    if "password_hash" not in member_columns:
        con.execute(
            "ALTER TABLE organization_member "
            "ADD COLUMN password_hash TEXT NOT NULL DEFAULT ''"
        )
    invitation_columns = {
        row[1] for row in con.execute("PRAGMA table_info(organization_invitation)")
    }
    if "purpose" not in invitation_columns:
        con.execute(
            "ALTER TABLE organization_invitation ADD COLUMN purpose TEXT NOT NULL "
            "DEFAULT 'claim' CHECK(purpose IN ('claim','credential'))"
        )
    if "reset" not in invitation_columns:
        con.execute(
            "ALTER TABLE organization_invitation ADD COLUMN reset INTEGER NOT NULL "
            "DEFAULT 0"
        )
    link_columns = {
        row[1] for row in con.execute("PRAGMA table_info(organization_link)")
    }
    if "revocation_cause" not in link_columns:
        con.execute(
            "ALTER TABLE organization_link ADD COLUMN revocation_cause TEXT NOT NULL DEFAULT ''"
        )
    con.execute(
        """CREATE UNIQUE INDEX IF NOT EXISTS organization_member_login
           ON organization_member(organization, login)
           WHERE login<>'' AND state<>'removed'"""
    )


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


def _workspace_institution_database(root, workspace):
    """Return an installed workspace's local database when it exists."""
    inventory, _ = _inventory(root, {workspace})
    item = inventory.get(workspace)
    if item is None:
        return None
    database = item["directory"] / "institution.sqlite"
    return database if database.is_file() else None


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
    try:
        row = con.execute(
            "SELECT * FROM organization_policy WHERE organization=?",
            (organization,),
        ).fetchone()
    except sqlite3.Error as error:
        _policy_corrupt("could not read organization policy: %s" % error)
    if row is None:
        return dict(enabled=False, revision="", rules=POLICY_RULES, scopes={}, ai={})
    document = _policy_document(row["rules"])
    return dict(enabled=bool(row["enabled"]), revision=row["revision"],
                rules=document["rules"], scopes=document["scopes"],
                ai=document["ai"], updated=row["updated"])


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
    try:
        policy = _policy(con, organization)
    except PolicyIntegrityError:
        abort(503, "The organization sharing policy is unreadable. Restore valid policy data before continuing.")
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


def _login(body):
    value = body.get("login") if isinstance(body, dict) else None
    if not isinstance(value, str):
        abort(400, "Enter a sign-in name.")
    value = value.strip().casefold()
    if (
        not 3 <= len(value) <= 40
        or LOGIN.fullmatch(value) is None
        or any(ord(character) < 32 for character in value)
    ):
        abort(400, "Use 3 to 40 lowercase letters, numbers, dots, dashes or underscores.")
    return value


def _anchor(con, workspace):
    organization = _organization(con)
    if organization is None:
        abort(404)
    identity = desktop_workspaces.workspace_identity(workspace)
    if identity is None or identity["id"] != organization["anchor_workspace"]:
        abort(404)
    return organization


def _organization_cookie(secure):
    return account_cookie("org", secure)


def _session_member(con, secure, organization, *, touch=True):
    digest = cookie_session(_organization_cookie(secure))
    if not digest:
        return None
    now = time.time()
    row = con.execute(
        """SELECT m.*,s.expires,s.last_active
           FROM organization_session s
           JOIN organization_member m ON m.id=s.member
           WHERE s.token_hash=? AND s.expires>? AND s.last_active>?
             AND m.state='active' AND m.organization=?""",
        (digest, now, now - IDLE_SECONDS, organization),
    ).fetchone()
    if row is None:
        con.execute(
            """DELETE FROM organization_session
               WHERE token_hash=? OR expires<=? OR member IN
                 (SELECT id FROM organization_member WHERE state<>'active')""",
            (digest, now),
        )
        return None
    if touch:
        con.execute(
            """UPDATE organization_session SET last_active=?
               WHERE token_hash=? AND expires>? AND last_active>?""",
            (now, digest, now, now - IDLE_SECONDS),
        )
    return row


def _limit(con, login, *, shared_peer=True):
    now = time.time()
    con.execute("DELETE FROM organization_auth_attempt WHERE expires<=?", (now,))
    peer = network_runtime.client_ip()
    # Behind the documented reverse proxy every client shares the proxy address.
    # The server path keeps the per-login bucket only, so one client cannot lock
    # every member out by exhausting the peer-wide bucket.
    if shared_peer:
        limits = ((peer, 120), (peer + "|" + login, 12))
    else:
        limits = (("shared|" + login, 12),)
    for value, maximum in limits:
        bucket = hashlib.sha256(("organization|" + value).encode("utf8")).hexdigest()
        row = con.execute(
            "SELECT attempts FROM organization_auth_attempt WHERE bucket=?", (bucket,)
        ).fetchone()
        if row and row[0] >= maximum:
            abort(429, "Too many attempts. Try again later.")


def _failed(con, login, *, shared_peer=True):
    now = time.time()
    peer = network_runtime.client_ip()
    if shared_peer:
        values = (peer, peer + "|" + login)
    else:
        values = ("shared|" + login,)
    for value in values:
        bucket = hashlib.sha256(("organization|" + value).encode("utf8")).hexdigest()
        con.execute(
            """INSERT INTO organization_auth_attempt VALUES(?,?,1)
               ON CONFLICT(bucket) DO UPDATE SET attempts=attempts+1""",
            (bucket, now + 600),
        )


def _member_payload(row):
    return dict(
        id=row["id"],
        name=row["name"],
        login=row["login"],
        role=row["role"],
        state=row["state"],
        joined=row["joined"],
    )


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
        """SELECT m.id,m.name,m.login,m.password_hash,m.role,m.state,m.joined,
                  i.expires AS invite_expires,i.reset AS invite_reset
           FROM organization_member m
           LEFT JOIN organization_invitation i ON i.member=m.id
           WHERE m.organization=? AND m.state<>'removed'
           ORDER BY CASE m.role WHEN 'owner' THEN 0 ELSE 1 END,
                    m.name COLLATE NOCASE, m.id""",
        (organization,),
    ).fetchall()
    now = time.time()
    return [dict(id=row["id"], name=row["name"], login=row["login"],
                 sign_in_ready=bool(row["password_hash"]),
                 role=row["role"], state=row["state"], joined=row["joined"],
                 invite_expires=row["invite_expires"],
                 reset_pending=bool(
                     row["invite_reset"] and row["invite_expires"]
                     and row["invite_expires"] > now
                 )) for row in rows]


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


def _team_session(workspace, secure):
    """The destination workspace account already signed in to this app."""
    database = workspace / "institution.sqlite"
    if not database.is_file():
        abort(409, "Set up this workspace before linking an organization account.")
    try:
        with closing(sqlite3.connect(database, timeout=30)) as con:
            con.row_factory = sqlite3.Row
            import team_accounts

            session = team_accounts.current(con, secure)
            con.commit()
            if session is None:
                abort(401, "Sign in to this workspace account first.")
            row = con.execute(
                "SELECT id,name,email,role,removed FROM team_member WHERE id=?",
                (session["id"],),
            ).fetchone()
    except sqlite3.Error:
        abort(503, "Could not read this workspace account. Try again.")
    if row is None or row["removed"] is not None:
        abort(401, "Sign in to this workspace account first.")
    return row


def _team_account_row(workspace, identifier):
    """Read one workspace account without trusting a request field."""
    database = workspace / "institution.sqlite"
    if not database.is_file():
        return None
    try:
        with closing(sqlite3.connect(
                database.as_uri() + "?mode=ro", uri=True, timeout=10)) as con:
            con.row_factory = sqlite3.Row
            return con.execute(
                "SELECT id,name,email,role,removed FROM team_member WHERE id=?",
                (identifier,),
            ).fetchone()
    except sqlite3.Error:
        return None


def _team_account_state(workspace, identifier):
    """Whether the linked account is available, and whether that is known.

    A missing database or account is a definite refusal. A transient database
    error is not: it must not silently revoke a healthy link.
    """
    database = workspace / "institution.sqlite"
    if not database.is_file():
        return False, True
    try:
        with closing(sqlite3.connect(
                database.as_uri() + "?mode=ro", uri=True, timeout=10)) as con:
            con.row_factory = sqlite3.Row
            row = con.execute(
                "SELECT removed FROM team_member WHERE id=?", (identifier,)
            ).fetchone()
            suspended = False
            try:
                suspended = con.execute(
                    "SELECT 1 FROM team_member_suspension WHERE member=?", (identifier,)
                ).fetchone() is not None
            except sqlite3.Error:
                suspended = False
    except sqlite3.Error:
        return False, False
    return bool(row is not None and row["removed"] is None and not suspended), True


def _link_workspace(con, organization, workspace):
    return con.execute(
        """SELECT * FROM organization_workspace
           WHERE organization=? AND workspace=? AND state='active'""",
        (organization, workspace),
    ).fetchone()


def _link_open(con, organization, member, workspace):
    return con.execute(
        """SELECT * FROM organization_link
           WHERE organization=? AND member=? AND workspace=?
             AND state IN ('proposed','active')""",
        (organization, member, workspace),
    ).fetchone()


def _link_latest(con, organization, member, workspace):
    return con.execute(
        """SELECT * FROM organization_link
           WHERE organization=? AND member=? AND workspace=?
           ORDER BY requested DESC,id DESC LIMIT 1""",
        (organization, member, workspace),
    ).fetchone()


def _link_target(con, organization, target):
    try:
        identifier = UUID(target).hex
    except (TypeError, ValueError):
        abort(404)
    row = con.execute(
        "SELECT * FROM organization_link WHERE organization=? AND id=?",
        (organization, identifier),
    ).fetchone()
    if row is None:
        abort(404)
    return row


def _link_payload(row, workspace_name):
    return dict(
        id=row["id"],
        workspace=dict(id=row["workspace"], name=workspace_name),
        state=row["state"],
        requested=row["requested"],
        expires=row["expires"],
        revision=row["revision"],
    )


def _expire_links(con, organization):
    now = time.time()
    rows = con.execute(
        """SELECT id,workspace FROM organization_link
           WHERE organization=? AND state='proposed' AND expires<=?""",
        (organization, now),
    ).fetchall()
    for row in rows:
        con.execute(
            """UPDATE organization_link
               SET state='expired',decided=?,decided_by='system:expired',revision=?
               WHERE id=? AND state='proposed'""",
            (now, uuid4().hex, row["id"]),
        )
        _audit(con, organization, "system:expired", "link_expired",
               row["workspace"], row["id"])


def _revoke_links(con, organization, actor, *, member=None, workspace=None, cause=""):
    rows = con.execute(
        """SELECT id,workspace,state FROM organization_link
           WHERE organization=? AND state IN ('proposed','active')
             AND (? IS NULL OR member=?)
             AND (? IS NULL OR workspace=?)""",
        (organization, member, member, workspace, workspace),
    ).fetchall()
    now = time.time()
    for row in rows:
        state = "revoked" if row["state"] == "active" else "canceled"
        con.execute(
            """UPDATE organization_link
               SET state=?,decided=?,decided_by=?,revision=?,revocation_cause=?
               WHERE id=? AND state=?""",
            (state, now, actor, uuid4().hex, cause if state == "revoked" else "",
             row["id"], row["state"]),
        )
        _audit(con, organization, actor,
               "link_revoked" if state == "revoked" else "link_canceled",
               row["workspace"], row["id"])


def _revoke_member_authority(con, organization, member, actor, *, cause="member_inactive"):
    """End organization-only authority for a member leaving active status.

    Sessions and every pending invitation are deleted, open account links are
    revoked and access requests are canceled. Nothing here writes to a
    workspace database; reactivation starts from this clean state.
    """
    con.execute("DELETE FROM organization_session WHERE member=?", (member,))
    con.execute("DELETE FROM organization_invitation WHERE member=?", (member,))
    con.execute(
        """UPDATE organization_access
           SET state='canceled',decided_by=?,decided=?,revision=?
           WHERE organization=? AND member=? AND state IN ('proposed','invited')""",
        (actor, time.time(), uuid4().hex, organization, member),
    )
    _revoke_links(con, organization, actor, member=member, cause=cause)


def _decide_link(con, organization, link, state, actor, action, *, cause=""):
    revision = uuid4().hex
    con.execute(
        """UPDATE organization_link
           SET state=?,decided=?,decided_by=?,revision=?,revocation_cause=?
           WHERE id=? AND state=?""",
        (state, time.time(), actor, revision, cause if state == "revoked" else "",
         link["id"], link["state"]),
    )
    _audit(con, organization, actor, action, link["workspace"], link["id"])
    return revision


def _revoke_unavailable_links(con, root, organization, *, workspace=None):
    rows = con.execute(
        """SELECT * FROM organization_link
           WHERE organization=? AND state='active'
             AND (? IS NULL OR workspace=?)""",
        (organization, workspace, workspace),
    ).fetchall()
    inventory, _conflicts = _inventory(root, {row["workspace"] for row in rows})
    for row in rows:
        entry = inventory.get(row["workspace"])
        if entry is None:
            continue
        available, known = _team_account_state(entry["directory"], row["team_account"])
        if known and not available:
            _decide_link(
                con, organization, row, "revoked", "system:account-unavailable",
                "link_revoked", cause="account_unavailable",
            )


def _member_link_rows(con, organization, member):
    rows = con.execute(
        """SELECT l.*,w.name AS workspace_name
           FROM organization_link l
           LEFT JOIN organization_workspace w
             ON w.organization=l.organization AND w.workspace=l.workspace
           WHERE l.organization=? AND l.member=?
           ORDER BY l.requested DESC,l.id""",
        (organization, member),
    ).fetchall()
    return [
        _link_payload(row, row["workspace_name"] or "Workspace")
        for row in rows
    ]


def _workspace_link_rows(con, organization, workspace):
    rows = con.execute(
        """SELECT l.*,m.name AS member_name,w.name AS workspace_name
           FROM organization_link l
           JOIN organization_member m ON m.id=l.member
           LEFT JOIN organization_workspace w
             ON w.organization=l.organization AND w.workspace=l.workspace
           WHERE l.organization=? AND l.workspace=? AND l.state IN ('proposed','active')
           ORDER BY l.requested DESC,l.id""",
        (organization, workspace),
    ).fetchall()
    return rows


def _access_target(target):
    try:
        return UUID(target).hex
    except (TypeError, ValueError):
        abort(404)


def _access_body(body):
    if not isinstance(body, dict):
        abort(400, "Choose an active member, enrolled workspace and workspace role.")
    member = body.get("member")
    workspace = body.get("workspace")
    role = body.get("role")
    if not isinstance(member, str):
        abort(400, "Choose an active organization member.")
    try:
        member = UUID(member).hex
    except ValueError:
        abort(400, "Choose an active organization member.")
    if (
        not isinstance(workspace, str)
        or desktop_workspaces.WORKSPACE_ID.fullmatch(workspace) is None
    ):
        abort(400, "Choose an enrolled workspace.")
    if role not in ACCESS_ROLES:
        abort(400, "Choose a member workspace role. Administrator and owner access are granted directly in the destination workspace.")
    return member, workspace, role


def _access_proposal(con, organization, target):
    row = con.execute(
        """SELECT * FROM organization_access
           WHERE organization=? AND id=?""",
        (organization["id"], _access_target(target)),
    ).fetchone()
    if row is None:
        abort(404)
    return row


def _access_rows(con, organization, workspace=None):
    clause = "" if workspace is None else " AND a.workspace=?"
    parameters = [organization] + ([workspace] if workspace is not None else [])
    rows = con.execute(
        f"""SELECT a.id,a.workspace,a.member,a.role,a.state,a.invitation,
                   a.created,a.decided,m.name AS member_name,
                   w.name AS workspace_name
            FROM organization_access a
            JOIN organization_member m ON m.id=a.member
            LEFT JOIN organization_workspace w
              ON w.organization=a.organization AND w.workspace=a.workspace
            WHERE a.organization=?{clause}
            ORDER BY CASE a.state WHEN 'proposed' THEN 0 ELSE 1 END,
                     a.created DESC, a.id
            LIMIT 40""",
        parameters,
    ).fetchall()
    return [dict(
        id=row["id"],
        workspace=row["workspace"],
        workspace_name=row["workspace_name"] or "Workspace",
        member=row["member"],
        member_name=row["member_name"],
        role=row["role"],
        state=row["state"],
        invitation=row["invitation"],
        created=row["created"],
        decided=row["decided"],
    ) for row in rows]


def _workspace_invitation(workspace, invitation, role):
    try:
        identifier = str(UUID(invitation))
    except (TypeError, ValueError):
        abort(400, "Choose a workspace invitation created by this workspace.")
    database = workspace / "institution.sqlite"
    if not database.is_file():
        abort(409, "Set up this workspace before creating an invitation.")
    try:
        with closing(sqlite3.connect(database.as_uri() + "?mode=ro", uri=True)) as con:
            con.row_factory = sqlite3.Row
            row = con.execute(
                "SELECT role,expires FROM team_invitation WHERE id=?",
                (identifier,),
            ).fetchone()
    except sqlite3.Error:
        abort(503, "Could not check the workspace invitation. Try again.")
    if row is None:
        abort(409, "Create a workspace invitation in this workspace first.")
    if row["role"] != role:
        abort(409, "Create the workspace invitation with the proposed role.")
    if row["expires"] <= time.time():
        abort(409, "Create a new workspace invitation. This one has expired.")
    return identifier


def _invitation_path(token, purpose="claim", reset=False):
    query = "?setup=1" if purpose == "credential" else ""
    if query and reset:
        query += "&reset=1"
    return "/organization/join" + query + "#" + token


def _invitation_url(token, purpose="claim", reset=False, base=None):
    return (base or network_runtime.public_origin()).rstrip("/") + _invitation_path(token, purpose, reset)


def _invitation_response(member, token, purpose="claim", reset=False, base=None):
    return dict(
        member=dict(id=member["id"], name=member["name"], role=member["role"],
                    state=member["state"]),
        path=_invitation_path(token, purpose, reset),
        url=_invitation_url(token, purpose, reset, base),
    )


def _store_sign_in_reset(con, organization, member, owner, token):
    """Replace this member's single-use organization sign-in reset."""
    now = time.time()
    con.execute(
        """INSERT INTO organization_invitation
           (id,organization,member,token_hash,expires,invited_by,created,purpose,reset)
           VALUES(?,?,?,?,?,?,?,'credential',1)
           ON CONFLICT(organization,member) DO UPDATE SET
           id=excluded.id,token_hash=excluded.token_hash,
           expires=excluded.expires,invited_by=excluded.invited_by,
           created=excluded.created,purpose='credential',reset=1""",
        (uuid4().hex, organization["id"], member["id"],
         _token_hash(token), now + INVITE_SECONDS, owner["id"], now),
    )
    con.execute(
        "UPDATE organization SET revision=? WHERE id=?",
        (uuid4().hex, organization["id"]),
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
            workspace_accounts=[],
            access=[],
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
        workspace_accounts=(
            _workspace_accounts_payload(root, con, organization["id"]) if owner_view else []
        ),
        access=(
            _access_rows(con, organization["id"])
            if owner_view
            else _access_rows(con, organization["id"], current_id)
            if current_id is not None
            else []
        ),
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
        workspace_accounts=[],
        access=[],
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


def _workspace_accounts_payload(root, con, organization_id, member_ids=None):
    """Linked workspace accounts with their current destination account state."""
    values = [organization_id]
    clause = ""
    if member_ids is not None:
        selected = list(dict.fromkeys(member_ids))
        if not selected:
            return []
        clause = " AND l.member IN (" + ",".join("?" for _ in selected) + ")"
        values.extend(selected)
    rows = con.execute(
        f"""SELECT l.id AS link,l.member,l.workspace,l.team_account,
                   m.name AS member_name,w.name AS workspace_name
            FROM organization_link l
            JOIN organization_member m ON m.id=l.member AND m.organization=l.organization
            JOIN organization_workspace w
              ON w.organization=l.organization AND w.workspace=l.workspace
            WHERE l.organization=? AND l.state='active' AND w.state='active'{clause}
            ORDER BY w.name COLLATE NOCASE,l.requested,l.id""",
        values,
    ).fetchall()
    if not rows:
        return []
    inventory, conflicts = _inventory(root, {row["workspace"] for row in rows})
    result = []
    for row in rows:
        entry = inventory.get(row["workspace"])
        account = dict(
            member=row["member"],
            member_name=row["member_name"],
            workspace=row["workspace"],
            workspace_name=row["workspace_name"] or "Workspace",
            account=row["team_account"],
            account_name="",
            account_email="",
            role=None,
            suspended=False,
            available=False,
            link=row["link"],
            state="conflict" if row["workspace"] in conflicts else ("active" if entry else "missing"),
        )
        if entry is not None:
            database = entry["directory"] / "institution.sqlite"
            if database.is_file():
                try:
                    with closing(sqlite3.connect(
                            database.resolve().as_uri() + "?mode=ro", uri=True, timeout=5)) as wc:
                        wc.row_factory = sqlite3.Row
                        found = wc.execute(
                            "SELECT id,name,email,role,removed FROM team_member WHERE id=?",
                            (row["team_account"],),
                        ).fetchone()
                        if found is not None:
                            account.update(
                                account_name=found["name"],
                                account_email=found["email"],
                                role=found["role"],
                                available=found["removed"] is None,
                            )
                            try:
                                account["suspended"] = wc.execute(
                                    "SELECT 1 FROM team_member_suspension WHERE member=?",
                                    (row["team_account"],),
                                ).fetchone() is not None
                            except sqlite3.Error:
                                account["suspended"] = False
                except sqlite3.Error:
                    pass
        result.append(account)
    return result


def _member_link_targets(con, organization_id, member_id, *, revoked_causes=()):
    """Links active now, plus explicitly named member-lifecycle revocations."""
    causes = tuple(dict.fromkeys(cause for cause in revoked_causes if cause))
    states = "l.state='active'"
    values = [organization_id, member_id]
    if causes:
        states += " OR (l.state='revoked' AND l.revocation_cause IN (" + ",".join("?" for _ in causes) + "))"
        values.extend(causes)
    rows = con.execute(
        f"""SELECT l.id AS link,l.member,l.workspace,l.team_account,
                   w.name AS workspace_name
            FROM organization_link l
            JOIN organization_workspace w
              ON w.organization=l.organization AND w.workspace=l.workspace
            WHERE l.organization=? AND l.member=? AND {states} AND w.state='active'
            ORDER BY CASE l.state WHEN 'active' THEN 0 ELSE 1 END,l.requested DESC,l.id""",
        values,
    ).fetchall()
    targets = {}
    for row in rows:
        key = (row["workspace"], row["team_account"])
        targets.setdefault(key, dict(
            workspace=row["workspace"],
            workspace_name=row["workspace_name"] or "Workspace",
            account=row["team_account"],
            member=row["member"],
            link=row["link"],
        ))
    return list(targets.values())


PROPAGATION_LABELS = {"suspend": "suspended", "reactivate": "reactivated", "remove": "removed"}


def _supersede_propagations(con, organization_id, member_id):
    con.execute(
        """UPDATE organization_propagation SET state='superseded',updated=?
           WHERE organization=? AND member=? AND state IN ('pending','partial')""",
        (time.time(), organization_id, member_id),
    )


def _queue_propagation(con, organization_id, member_id, action, actor, targets):
    """Persist one member transition's workspace targets in the organization database."""
    if action not in PROPAGATION_LABELS:
        abort(400)
    _supersede_propagations(con, organization_id, member_id)
    if not targets:
        return None
    now = time.time()
    intent_id = uuid4().hex
    con.execute(
        """INSERT INTO organization_propagation
           (id,organization,member,action,actor,state,created,updated)
           VALUES(?,?,?,?,?,'pending',?,?)""",
        (intent_id, organization_id, member_id, action, actor, now, now),
    )
    con.executemany(
        """INSERT INTO organization_propagation_target
           (intent,position,workspace,workspace_name,account,status,reason,
            retryable,outcome_revision,audited_revision,updated)
           VALUES(?,?,?,?,?,'pending','',0,1,0,?)""",
        [(intent_id, position, target["workspace"], target["workspace_name"], target["account"], now)
         for position, target in enumerate(targets)],
    )
    return intent_id


def _apply_propagation_target(root, inventory, conflicts, organization_id, intent, target):
    action = intent["action"]
    base = dict(workspace=target["workspace"], workspace_name=target["workspace_name"],
                account=target["account"])
    workspace_id = target["workspace"]
    entry = inventory.get(workspace_id)
    if entry is None:
        return dict(base, status="skipped",
                    reason="conflict" if workspace_id in conflicts else "workspace_unavailable"), 0
    database = entry["directory"] / "institution.sqlite"
    if not database.is_file():
        return dict(base, status="skipped", reason="workspace_unavailable"), 0
    event_action = "organization_member_" + PROPAGATION_LABELS[action]
    try:
        with closing(sqlite3.connect(database, timeout=30)) as con:
            con.row_factory = sqlite3.Row
            con.execute("PRAGMA busy_timeout=30000")
            con.execute("PRAGMA foreign_keys=ON")
            con.execute("BEGIN IMMEDIATE")
            try:
                import team_accounts
                team_accounts.initialize_permissions(con)
                applied = con.execute(
                    """SELECT 1 FROM team_membership_event
                       WHERE action=? AND subject=? AND detail=? AND at>=?""",
                    (event_action, target["account"], organization_id, intent["created"] - 0.001),
                ).fetchone()
                if applied is not None:
                    con.rollback()
                    return dict(base, status="updated", reason=""), 0
                row = con.execute(
                    "SELECT id,role,removed FROM team_member WHERE id=?",
                    (target["account"],),
                ).fetchone()
                if row is None or row["removed"] is not None:
                    con.rollback()
                    return dict(base, status="skipped", reason="account_unavailable"), 0
                if row["role"] == "owner":
                    con.rollback()
                    return dict(base, status="skipped", reason="workspace_owner"), 0
                if action == "suspend":
                    existing = con.execute(
                        "SELECT reason FROM team_member_suspension WHERE member=?",
                        (target["account"],),
                    ).fetchone()
                    if (existing is not None and existing["reason"]
                            and not existing["reason"].startswith("organization:")):
                        con.rollback()
                        return dict(base, status="skipped", reason="other_suspension"), 0
                    changed = team_accounts.suspend_account(
                        con, target["account"], "organization:" + organization_id,
                    )
                elif action == "reactivate":
                    if not team_accounts.account_suspended(con, target["account"]):
                        con.rollback()
                        return dict(base, status="skipped", reason="no_change"), 0
                    suspension = con.execute(
                        "SELECT reason FROM team_member_suspension WHERE member=?",
                        (target["account"],),
                    ).fetchone()
                    if (suspension is not None and suspension["reason"]
                            and not suspension["reason"].startswith("organization:")):
                        con.rollback()
                        return dict(base, status="skipped", reason="other_suspension"), 0
                    changed = team_accounts.reactivate_account(con, target["account"])
                else:
                    changed = team_accounts.remove_account(con, target["account"])
                if not changed:
                    con.rollback()
                    return dict(base, status="skipped", reason="no_change"), 0
                team_accounts.note(
                    con, intent["actor"], event_action, target["account"], organization_id,
                )
                con.commit()
                return dict(base, status="updated", reason=""), 0
            except Exception:
                con.rollback()
                raise
    except (sqlite3.Error, OSError):
        return dict(base, status="failed", reason="workspace_error"), 1


def _save_propagation_outcome(root, intent_id, target, result, retryable):
    with closing(_connect(root)) as con:
        con.execute("BEGIN IMMEDIATE")
        current = con.execute(
            """SELECT status,reason,retryable,outcome_revision
               FROM organization_propagation_target
               WHERE intent=? AND workspace=? AND account=?""",
            (intent_id, target["workspace"], target["account"]),
        ).fetchone()
        if current is None or current["status"] not in ("pending", "failed"):
            con.rollback()
            return
        if current["status"] == "failed" and not current["retryable"]:
            con.rollback()
            return
        if current["status"] != result["status"] or current["reason"] != result["reason"]:
            con.execute(
                """UPDATE organization_propagation_target
                   SET status=?,reason=?,retryable=?,outcome_revision=?,updated=?
                   WHERE intent=? AND workspace=? AND account=?""",
                (result["status"], result["reason"], int(retryable),
                 current["outcome_revision"] + 1, time.time(),
                 intent_id, target["workspace"], target["account"]),
            )
        con.commit()


def _refresh_propagation_state(con, intent_id):
    intent = con.execute(
        "SELECT state FROM organization_propagation WHERE id=?", (intent_id,),
    ).fetchone()
    if intent is None or intent["state"] == "superseded":
        return
    rows = con.execute(
        "SELECT status,retryable FROM organization_propagation_target WHERE intent=?", (intent_id,),
    ).fetchall()
    if any(row["status"] == "pending" for row in rows):
        state = "pending"
    elif any(row["status"] == "failed" and row["retryable"] for row in rows):
        state = "partial"
    else:
        state = "completed"
    con.execute("UPDATE organization_propagation SET state=?,updated=? WHERE id=?",
                (state, time.time(), intent_id))


def _propagation_results(root, intent_id):
    with closing(_connect(root)) as con:
        rows = con.execute(
            """SELECT workspace,workspace_name,account,status,reason
               FROM organization_propagation_target WHERE intent=? ORDER BY position""",
            (intent_id,),
        ).fetchall()
    return [dict(row) for row in rows]


def _process_propagation(root, intent_id):
    with closing(_connect(root)) as con:
        intent = con.execute(
            "SELECT * FROM organization_propagation WHERE id=?", (intent_id,),
        ).fetchone()
        if intent is None:
            return []
        pending = ([] if intent["state"] == "superseded" else con.execute(
            """SELECT * FROM organization_propagation_target
               WHERE intent=? AND (status='pending' OR (status='failed' AND retryable=1))
               ORDER BY position""",
            (intent_id,),
        ).fetchall())
    if pending:
        inventory, conflicts = _inventory(root, {row["workspace"] for row in pending})
        for target in pending:
            result, retryable = _apply_propagation_target(
                root, inventory, conflicts, intent["organization"], intent, target,
            )
            _save_propagation_outcome(root, intent_id, target, result, retryable)
        with closing(_connect(root)) as con:
            con.execute("BEGIN IMMEDIATE")
            _refresh_propagation_state(con, intent_id)
            con.commit()
    return _propagation_results(root, intent_id)


def _flush_propagation_audits(root, organization_id=None):
    with closing(_connect(root)) as con:
        con.execute("BEGIN IMMEDIATE")
        try:
            clause = " AND p.organization=?" if organization_id is not None else ""
            values = (organization_id,) if organization_id is not None else ()
            rows = con.execute(
                f"""SELECT t.intent,t.workspace,t.account,t.status,t.reason,
                           t.outcome_revision,p.organization,p.member,p.action,p.actor
                    FROM organization_propagation_target t
                    JOIN organization_propagation p ON p.id=t.intent
                    WHERE t.status<>'pending' AND t.audited_revision<t.outcome_revision{clause}
                    ORDER BY p.created,t.position""",
                values,
            ).fetchall()
            for row in rows:
                detail = f"member:{row['member']}:account:{row['account']}"
                if row["status"] == "updated":
                    _audit(con, row["organization"], row["actor"],
                           "workspace_member_" + PROPAGATION_LABELS.get(row["action"], row["action"]),
                           row["workspace"], detail)
                else:
                    _audit(con, row["organization"], row["actor"], "workspace_propagation_skipped",
                           row["workspace"], detail + ":" + row["reason"])
                con.execute(
                    """UPDATE organization_propagation_target SET audited_revision=?
                       WHERE intent=? AND workspace=? AND account=?""",
                    (row["outcome_revision"], row["intent"], row["workspace"], row["account"]),
                )
            con.commit()
        except Exception:
            con.rollback()
            raise


def _flush_organization_audit_outbox(root, organization_id=None):
    with closing(_connect(root)) as con:
        con.execute("BEGIN IMMEDIATE")
        try:
            clause = " WHERE organization=?" if organization_id is not None else ""
            values = (organization_id,) if organization_id is not None else ()
            rows = con.execute(
                "SELECT * FROM organization_audit_outbox" + clause + " ORDER BY created,id",
                values,
            ).fetchall()
            for row in rows:
                _audit(con, row["organization"], row["actor"], row["action"],
                       row["workspace"], row["detail"])
                con.execute("DELETE FROM organization_audit_outbox WHERE id=?", (row["id"],))
            con.commit()
        except Exception:
            con.rollback()
            raise


def _retry_pending_organization_work(root, organization_id=None):
    """Retry durable propagation targets and flush pending audit events."""
    _flush_propagation_audits(root, organization_id)
    _flush_organization_audit_outbox(root, organization_id)
    with closing(_connect(root)) as con:
        clause = " AND organization=?" if organization_id is not None else ""
        values = (organization_id,) if organization_id is not None else ()
        intents = con.execute(
            "SELECT id FROM organization_propagation WHERE state IN ('pending','partial')"
            + clause + " ORDER BY created,id",
            values,
        ).fetchall()
    for intent in intents:
        _process_propagation(root, intent["id"])
    _flush_propagation_audits(root, organization_id)
    _flush_organization_audit_outbox(root, organization_id)


def _run_propagation(root, organization_id, intent_id):
    results = _process_propagation(root, intent_id) if intent_id else []
    _flush_propagation_audits(root, organization_id)
    _flush_organization_audit_outbox(root, organization_id)
    return results


def _workspace_role_target(con, organization, member, workspace_id):
    if (not isinstance(workspace_id, str)
            or desktop_workspaces.WORKSPACE_ID.fullmatch(workspace_id) is None):
        abort(400, "Choose an enrolled workspace.")
    if _link_workspace(con, organization["id"], workspace_id) is None:
        abort(409, "Enroll the destination workspace first.")
    link = con.execute(
        """SELECT * FROM organization_link
           WHERE organization=? AND member=? AND workspace=? AND state='active'""",
        (organization["id"], member["id"], workspace_id),
    ).fetchone()
    if link is None:
        abort(409, "Link this member's workspace account before changing its role.")
    return link


def _propagate_value(body):
    if body is None:
        return False
    if not isinstance(body, dict):
        abort(400, "Choose whether to apply this change to linked workspace accounts.")
    propagate = body.get("propagate", False)
    if type(propagate) is not bool:
        abort(400, "Choose whether to apply this change to linked workspace accounts.")
    return propagate


def _propagate_flag():
    return _propagate_value(request.get_json(silent=True))


def _role_workspace_database(root, workspace_id):
    inventory, conflicts = _inventory(root, {workspace_id})
    if workspace_id in conflicts:
        abort(409, "This workspace has conflicting local identities. Resolve the conflict first.")
    entry = inventory.get(workspace_id)
    if entry is None:
        abort(409, "The destination workspace is unavailable.")
    database = entry["directory"] / "institution.sqlite"
    if not database.is_file():
        abort(409, "Set up the destination workspace before changing its role.")
    return database


def _workspace_account_role(root, workspace_id, account_id, role):
    import team_accounts

    if role not in team_accounts.ROLES:
        abort(400, "Choose Administrator, Contributor Plus, Contributor or Viewer.")
    database = _role_workspace_database(root, workspace_id)
    try:
        with closing(sqlite3.connect(database, timeout=30)) as con:
            con.row_factory = sqlite3.Row
            con.execute("PRAGMA busy_timeout=30000")
            found = con.execute(
                "SELECT role,removed FROM team_member WHERE id=?", (account_id,),
            ).fetchone()
            if found is None or found["removed"] is not None:
                abort(409, "The linked workspace account is unavailable.")
            if found["role"] == "owner":
                abort(409, "The workspace Owner role is managed in the destination workspace.")
            return found["role"]
    except sqlite3.Error:
        abort(503, "Could not change this workspace account role. Try again.")


def _queue_workspace_role_audit(root, organization_id, actor, workspace_id,
                                member_id, account_id, previous, role):
    detail = f"member:{member_id}:account:{account_id}:{previous}->{role}"
    dedupe = f"role:{organization_id}:{workspace_id}:{detail}"
    with closing(_connect(root)) as con:
        con.execute("BEGIN IMMEDIATE")
        existing = con.execute(
            "SELECT id FROM organization_audit_outbox WHERE dedupe_key=?",
            (dedupe,),
        ).fetchone()
        if existing is not None:
            con.rollback()
            return existing["id"], False
        outbox_id = uuid4().hex
        con.execute(
            """INSERT INTO organization_audit_outbox
               (id,organization,actor,action,workspace,detail,dedupe_key,created)
               VALUES(?,?,?,?,?,?,?,?)""",
            (outbox_id, organization_id, actor, "workspace_role_changed", workspace_id,
             detail, dedupe, time.time()),
        )
        con.commit()
        return outbox_id, True


def _discard_audit_outbox(root, outbox_id):
    try:
        with closing(_connect(root)) as con:
            con.execute("BEGIN IMMEDIATE")
            con.execute("DELETE FROM organization_audit_outbox WHERE id=?", (outbox_id,))
            con.commit()
    except sqlite3.Error:
        logger.error("Could not discard unused organization audit outbox row %s", outbox_id)


def _change_workspace_account_role(root, workspace_id, account_id, role, actor):
    import team_accounts

    if role not in team_accounts.ROLES:
        abort(400, "Choose Administrator, Contributor Plus, Contributor or Viewer.")
    database = _role_workspace_database(root, workspace_id)
    try:
        with closing(sqlite3.connect(database, timeout=30)) as con:
            con.row_factory = sqlite3.Row
            con.execute("PRAGMA busy_timeout=30000")
            con.execute("PRAGMA foreign_keys=ON")
            con.execute("BEGIN IMMEDIATE")
            try:
                team_accounts.initialize_permissions(con)
                found = con.execute(
                    "SELECT role,removed FROM team_member WHERE id=?", (account_id,),
                ).fetchone()
                if found is None or found["removed"] is not None:
                    con.rollback()
                    abort(409, "The linked workspace account is unavailable.")
                if found["role"] == "owner":
                    con.rollback()
                    abort(409, "The workspace Owner role is managed in the destination workspace.")
                previous = found["role"]
                if previous == role:
                    con.rollback()
                    return previous, False
                previous = team_accounts.set_account_role(con, account_id, role)
                if previous is None:
                    con.rollback()
                    abort(409, "The linked workspace account is unavailable.")
                team_accounts.note(
                    con, actor, "organization_role_changed", account_id,
                    previous + " -> " + role,
                )
                con.commit()
                return previous, True
            except Exception:
                try:
                    con.rollback()
                except sqlite3.Error:
                    pass
                raise
    except sqlite3.Error:
        abort(503, "Could not change this workspace account role. Try again.")


def _change_organization_workspace_role(root, organization_id, actor, workspace_id,
                                        member_id, account_id, role):
    """Durably audit one linked workspace role change across both databases."""
    try:
        previous = _workspace_account_role(root, workspace_id, account_id, role)
        if previous != role:
            outbox_id, created = _queue_workspace_role_audit(
                root, organization_id, actor, workspace_id, member_id, account_id, previous, role,
            )
        else:
            outbox_id, created = None, False
    except sqlite3.Error:
        abort(503, "Could not record this workspace role change. Try again.")
    if previous != role:
        try:
            _, changed = _change_workspace_account_role(root, workspace_id, account_id, role, actor)
        except Exception:
            if created:
                _discard_audit_outbox(root, outbox_id)
            raise
        if not changed and created:
            _discard_audit_outbox(root, outbox_id)
    try:
        _flush_organization_audit_outbox(root, organization_id)
    except sqlite3.Error:
        abort(503, "The workspace role changed, but its organization audit event could not be recorded. Retry to finish recording it.")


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
            document = _policy_document(policy_row["rules"])
            result = dict(
                enabled=True,
                revision=policy_row["revision"],
                rules=document["rules"],
                decision=decision,
                workspace_revision=workspace_row["revision"],
                title=POLICY_TITLE,
                description=POLICY_DESCRIPTION,
            )
            if document["scopes"]:
                result["scopes"] = document["scopes"]
            if document["ai"]:
                result["ai"] = document["ai"]
            return result
    except sqlite3.Error as error:
        logger.error("Could not read the organization sharing policy: %s", error)
        raise PolicyIntegrityError("The organization sharing policy is unreadable.") from error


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
                if accepted:
                    local_database = _workspace_institution_database(self.root, self.workspace)
                    if local_database is not None:
                        try:
                            import team_sharing_policy as sharing_policy

                            with closing(sqlite3.connect(local_database, timeout=5)) as local_con:
                                local_con.row_factory = sqlite3.Row
                                scopes = _policy_document(policy["rules"])["scopes"]
                                if not isinstance(scopes, dict) or any(
                                    sharing_policy.canonical_folder_scope(key) is None
                                    or sharing_policy.resolve_folder_scope(local_con, key) is None
                                    for key in scopes
                                ):
                                    con.rollback()
                                    abort(409, "Create every folder used by the organization sharing policy before accepting it.")
                        except sqlite3.Error:
                            con.rollback()
                            abort(503, "Could not verify this workspace's folders for the organization policy. Try again.")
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
        except PolicyIntegrityError:
            abort(503, "The organization sharing policy is unreadable. Restore valid policy data before deciding.")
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
            _retry_pending_organization_work(root)
        except sqlite3.Error:
            abort(503, "Could not record pending organization audit events. Try again.")
        try:
            with closing(_connect(root)) as con:
                return jsonify(_payload(con, root, workspace, root == workspace))
        except sqlite3.Error:
            abort(503, "The local organization directory is unavailable. Try again.")

    @shell.post("/desktop/api/organization/access")
    def propose_organization_access():
        same_origin(False)
        authorized()
        if root != workspace:
            abort(403, "Propose workspace access from the primary workspace.")
        if not _database(root).is_file():
            abort(409, "Create the local organization from the primary workspace first.")
        member_id, workspace_id, role = _access_body(request.get_json(silent=True))
        inventory, conflicts = _inventory(root, {workspace_id})
        if workspace_id in conflicts:
            abort(409, "This workspace has conflicting local identities. Resolve the conflict first.")
        if workspace_id not in inventory:
            abort(409, "Enroll the destination workspace before proposing access.")
        now = time.time()
        try:
            with closing(_connect(root)) as con:
                con.execute("BEGIN IMMEDIATE")
                organization = _organization(con)
                if organization is None:
                    con.rollback()
                    abort(409, "Create the local organization from the primary workspace first.")
                member = _member(con, organization, member_id)
                if member["role"] != "member" or member["state"] != "active":
                    con.rollback()
                    abort(409, "Choose an active organization member.")
                workspace_row = con.execute(
                    """SELECT * FROM organization_workspace
                       WHERE organization=? AND workspace=? AND state='active'""",
                    (organization["id"], workspace_id),
                ).fetchone()
                if workspace_row is None:
                    con.rollback()
                    abort(409, "Enroll the destination workspace before proposing access.")
                existing = con.execute(
                    """SELECT 1 FROM organization_access
                       WHERE organization=? AND workspace=? AND member=?
                         AND state='proposed'""",
                    (organization["id"], workspace_id, member_id),
                ).fetchone()
                if existing is not None:
                    con.rollback()
                    abort(409, "An access request already exists for this member and workspace.")
                owner = _ensure_owner(con, organization, workspace)
                con.execute(
                    """INSERT INTO organization_access
                       (id,organization,workspace,member,role,state,invitation,
                        proposed_by,decided_by,created,decided,revision)
                       VALUES(?,?,?,?,?,'proposed',NULL,?,NULL,?,NULL,?)""",
                    (uuid4().hex, organization["id"], workspace_id, member_id,
                     role, owner["id"], now, uuid4().hex),
                )
                con.execute(
                    "UPDATE organization SET revision=? WHERE id=?",
                    (uuid4().hex, organization["id"]),
                )
                _audit(con, organization["id"], "member:" + owner["id"],
                       "access_proposed", workspace_id, role)
                con.commit()
        except sqlite3.IntegrityError:
            abort(409, "An access request already exists for this member and workspace.")
        except sqlite3.Error:
            abort(503, "Could not save the workspace access request. Try again.")
        with closing(_connect(root)) as con:
            return jsonify(_payload(con, root, workspace, True)), 201

    @shell.post("/desktop/api/organization/access/<string:target>/approve")
    def approve_organization_access(target):
        same_origin(False)
        authorized()
        if not _database(root).is_file():
            abort(404)
        identity = desktop_workspaces.workspace_identity(workspace)
        if identity is None:
            abort(409, "Restore this workspace's workspace.json before approving access.")
        body = request.get_json(silent=True)
        invitation = body.get("invitation") if isinstance(body, dict) else None
        if not isinstance(invitation, str):
            abort(400, "Choose a workspace invitation created by this workspace.")
        now = time.time()
        try:
            with closing(_connect(root)) as con:
                con.execute("BEGIN IMMEDIATE")
                organization = _organization(con)
                if organization is None:
                    con.rollback()
                    abort(404)
                proposal = _access_proposal(con, organization, target)
                if proposal["workspace"] != identity["id"]:
                    con.rollback()
                    abort(403, "Only the destination workspace owner can approve this request.")
                if proposal["state"] != "proposed":
                    con.rollback()
                    abort(409, "This access request is no longer waiting for approval.")
                member = con.execute(
                    "SELECT state FROM organization_member WHERE id=?",
                    (proposal["member"],),
                ).fetchone()
                if member is None or member["state"] != "active":
                    con.rollback()
                    abort(409, "The organization member is not active.")
                workspace_row = con.execute(
                    """SELECT 1 FROM organization_workspace
                       WHERE organization=? AND workspace=? AND state='active'""",
                    (organization["id"], identity["id"]),
                ).fetchone()
                if workspace_row is None:
                    con.rollback()
                    abort(409, "Enroll this workspace in the organization before approving access.")
                invitation = _workspace_invitation(
                    workspace, invitation, proposal["role"],
                )
                con.execute(
                    """UPDATE organization_access
                       SET state='invited',invitation=?,decided_by=?,decided=?,revision=?
                       WHERE organization=? AND id=?""",
                    (invitation, "workspace:" + identity["id"], now, uuid4().hex,
                     organization["id"], proposal["id"]),
                )
                con.execute(
                    "UPDATE organization SET revision=? WHERE id=?",
                    (uuid4().hex, organization["id"]),
                )
                _audit(con, organization["id"], "workspace:" + identity["id"],
                       "access_invited", identity["id"], proposal["role"])
                con.commit()
        except sqlite3.IntegrityError:
            abort(409, "Could not approve this access request. Try again.")
        except sqlite3.Error:
            abort(503, "Could not approve this access request. Try again.")
        with closing(_connect(root)) as con:
            return jsonify(_payload(con, root, workspace, root == workspace))

    @shell.post("/desktop/api/organization/access/<string:target>/decline")
    def decline_organization_access(target):
        same_origin(False)
        authorized()
        if not _database(root).is_file():
            abort(404)
        identity = desktop_workspaces.workspace_identity(workspace)
        if identity is None:
            abort(409, "Restore this workspace's workspace.json before declining access.")
        try:
            with closing(_connect(root)) as con:
                con.execute("BEGIN IMMEDIATE")
                organization = _organization(con)
                if organization is None:
                    con.rollback()
                    abort(404)
                proposal = _access_proposal(con, organization, target)
                if proposal["workspace"] != identity["id"]:
                    con.rollback()
                    abort(403, "Only the destination workspace owner can decline this request.")
                if proposal["state"] != "proposed":
                    con.rollback()
                    abort(409, "This access request is no longer waiting for approval.")
                now = time.time()
                con.execute(
                    """UPDATE organization_access
                       SET state='declined',decided_by=?,decided=?,revision=?
                       WHERE organization=? AND id=?""",
                    ("workspace:" + identity["id"], now, uuid4().hex,
                     organization["id"], proposal["id"]),
                )
                con.execute(
                    "UPDATE organization SET revision=? WHERE id=?",
                    (uuid4().hex, organization["id"]),
                )
                _audit(con, organization["id"], "workspace:" + identity["id"],
                       "access_declined", identity["id"], proposal["role"])
                con.commit()
        except sqlite3.Error:
            abort(503, "Could not decline this access request. Try again.")
        with closing(_connect(root)) as con:
            return jsonify(_payload(con, root, workspace, root == workspace))

    @shell.post("/desktop/api/organization/access/<string:target>/cancel")
    def cancel_organization_access(target):
        same_origin(False)
        authorized()
        if root != workspace:
            abort(403, "Cancel access requests from the primary workspace.")
        if not _database(root).is_file():
            abort(404)
        try:
            with closing(_connect(root)) as con:
                con.execute("BEGIN IMMEDIATE")
                organization = _organization(con)
                if organization is None:
                    con.rollback()
                    abort(404)
                proposal = _access_proposal(con, organization, target)
                if proposal["state"] != "proposed":
                    con.rollback()
                    abort(409, "Only a request awaiting workspace-owner approval can be canceled.")
                owner = _ensure_owner(con, organization, workspace)
                now = time.time()
                con.execute(
                    """UPDATE organization_access
                       SET state='canceled',decided_by=?,decided=?,revision=?
                       WHERE organization=? AND id=?""",
                    ("member:" + owner["id"], now, uuid4().hex,
                     organization["id"], proposal["id"]),
                )
                con.execute(
                    "UPDATE organization SET revision=? WHERE id=?",
                    (uuid4().hex, organization["id"]),
                )
                _audit(con, organization["id"], "member:" + owner["id"],
                       "access_canceled", proposal["workspace"], proposal["role"])
                con.commit()
        except sqlite3.Error:
            abort(503, "Could not cancel this access request. Try again.")
        with closing(_connect(root)) as con:
            return jsonify(_payload(con, root, workspace, True))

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
        local_database = _workspace_institution_database(root, identity["id"]) if identity else None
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
                previous = (_policy_document(current["rules"]) if current
                            else dict(rules=POLICY_RULES, scopes={}, ai={}))
                candidate_rules = (
                    _validate_organization_rules(body["rules"]) if "rules" in body
                    else previous["rules"]
                )
                if "scopes" in body and local_database is not None:
                    with closing(sqlite3.connect(local_database, timeout=5)) as local_con:
                        local_con.row_factory = sqlite3.Row
                        candidate_scopes = _validate_organization_scopes(body["scopes"], local_con)
                else:
                    candidate_scopes = (
                        _validate_organization_scopes(body["scopes"]) if "scopes" in body
                        else previous["scopes"]
                    )
                candidate_ai = (
                    _validate_organization_ai(body["ai"]) if "ai" in body
                    else previous["ai"]
                )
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
                     _serialize_organization_policy(candidate_rules, candidate_scopes, candidate_ai),
                     actor, time.time()),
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
        except PolicyIntegrityError:
            abort(503, "The organization sharing policy is unreadable. Restore valid policy data before saving.")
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
                    con.execute(
                        """UPDATE organization_access
                           SET state='canceled',decided_by=?,decided=?,revision=?
                           WHERE organization=? AND workspace=? AND state='proposed'""",
                        ("workspace:" + (current_id or "unknown"), time.time(),
                         uuid4().hex, organization["id"], identifier),
                    )
                    _revoke_links(
                        con, organization["id"],
                        "workspace:" + (current_id or "unknown"),
                        workspace=identifier, cause="workspace_unenrolled",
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
                       (id,organization,member,token_hash,expires,invited_by,created,purpose)
                       VALUES(?,?,?,?,?,?,?,'claim')""",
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
                       (id,organization,member,token_hash,expires,invited_by,created,purpose)
                       VALUES(?,?,?,?,?,?,?,'claim')
                       ON CONFLICT(organization,member) DO UPDATE SET
                       id=excluded.id,token_hash=excluded.token_hash,
                       expires=excluded.expires,invited_by=excluded.invited_by,
                       created=excluded.created,purpose='claim'""",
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

    @shell.post("/desktop/api/organization/members/<string:target>/sign-in")
    def issue_organization_sign_in(target):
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
                organization = _anchor(con, workspace)
                member = _member(con, organization, target)
                if member["state"] != "active":
                    con.rollback()
                    abort(409, "Only active members can set up organization sign-in.")
                if member["password_hash"]:
                    con.rollback()
                    abort(409, "Organization sign-in is already set up for this member.")
                owner = _ensure_owner(con, organization, workspace)
                con.execute(
                    """INSERT INTO organization_invitation
                       (id,organization,member,token_hash,expires,invited_by,created,purpose)
                       VALUES(?,?,?,?,?,?,?,'credential')
                       ON CONFLICT(organization,member) DO UPDATE SET
                       id=excluded.id,token_hash=excluded.token_hash,
                       expires=excluded.expires,invited_by=excluded.invited_by,
                       created=excluded.created,purpose='credential',reset=0""",
                    (uuid4().hex, organization["id"], member["id"],
                     _token_hash(token), expires, owner["id"], now),
                )
                con.execute(
                    "UPDATE organization SET revision=? WHERE id=?",
                    (uuid4().hex, organization["id"]),
                )
                _audit(con, organization["id"], "member:" + owner["id"],
                       "sign_in_setup_issued", None, "member")
                con.commit()
                row = con.execute(
                    "SELECT * FROM organization_member WHERE id=?", (member["id"],)
                ).fetchone()
        except sqlite3.Error:
            abort(503, "Could not prepare organization sign-in. Try again.")
        return jsonify(_invitation_response(row, token, "credential"))

    @shell.post("/desktop/api/organization/members/<string:target>/sign-in/reset")
    def reset_organization_sign_in(target):
        same_origin(False)
        authorized()
        if root != workspace:
            abort(403, "Manage organization members from the primary workspace.")
        if not _database(root).is_file():
            abort(404)
        token = secrets.token_urlsafe(32)
        try:
            with closing(_connect(root)) as con:
                con.execute("BEGIN IMMEDIATE")
                organization = _anchor(con, workspace)
                member = _member(con, organization, target)
                if member["role"] == "owner":
                    con.rollback()
                    abort(409, "The organization owner cannot reset sign-in here.")
                if member["state"] != "active":
                    con.rollback()
                    abort(409, "Only active members can reset organization sign-in.")
                if not member["password_hash"]:
                    con.rollback()
                    abort(409, "Organization sign-in is not set up for this member.")
                owner = _ensure_owner(con, organization, workspace)
                _store_sign_in_reset(con, organization, member, owner, token)
                _audit(con, organization["id"], "member:" + owner["id"],
                       "sign_in_reset_issued", None, "member")
                con.commit()
                row = con.execute(
                    "SELECT * FROM organization_member WHERE id=?", (member["id"],)
                ).fetchone()
        except sqlite3.Error:
            abort(503, "Could not prepare organization sign-in reset. Try again.")
        return jsonify(_invitation_response(row, token, "credential", reset=True))

    @shell.delete("/desktop/api/organization/members/<string:target>/sign-in/reset")
    def cancel_organization_sign_in_reset(target):
        same_origin(False)
        authorized()
        if root != workspace:
            abort(403, "Manage organization members from the primary workspace.")
        if not _database(root).is_file():
            abort(404)
        try:
            with closing(_connect(root)) as con:
                con.execute("BEGIN IMMEDIATE")
                organization = _anchor(con, workspace)
                member = _member(con, organization, target)
                if member["role"] == "owner":
                    con.rollback()
                    abort(409, "The organization owner has no reset link to cancel.")
                if member["state"] != "active":
                    con.rollback()
                    abort(409, "Only active members can have a reset link canceled.")
                invitation = con.execute(
                    """SELECT id FROM organization_invitation
                       WHERE organization=? AND member=? AND reset=1""",
                    (organization["id"], member["id"]),
                ).fetchone()
                if invitation is None:
                    con.rollback()
                    abort(409, "There is no pending reset link to cancel.")
                con.execute(
                    "DELETE FROM organization_invitation WHERE id=?",
                    (invitation["id"],),
                )
                owner = _ensure_owner(con, organization, workspace)
                con.execute(
                    "UPDATE organization SET revision=? WHERE id=?",
                    (uuid4().hex, organization["id"]),
                )
                _audit(con, organization["id"], "member:" + owner["id"],
                       "sign_in_reset_canceled", None, "member")
                con.commit()
        except sqlite3.Error:
            abort(503, "Could not cancel this organization sign-in reset. Try again.")
        return "", 204

    @shell.post("/desktop/api/organization/members/<string:target>/suspend")
    def suspend_organization_member(target):
        same_origin(False)
        authorized()
        if root != workspace:
            abort(403, "Manage organization members from the primary workspace.")
        if not _database(root).is_file():
            abort(404)
        propagate = _propagate_flag()
        organization_id = owner_actor = member_id = None
        targets = []
        intent_id = None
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
                con.execute(
                    "DELETE FROM organization_session WHERE member=?", (member["id"],)
                )
                con.execute(
                    "DELETE FROM organization_invitation WHERE member=? AND reset=1",
                    (member["id"],),
                )
                owner = _ensure_owner(con, organization, workspace)
                organization_id = organization["id"]
                owner_actor = "member:" + owner["id"]
                member_id = member["id"]
                if propagate:
                    targets = _member_link_targets(con, organization_id, member_id)
                intent_id = _queue_propagation(
                    con, organization_id, member_id, "suspend", owner_actor,
                    targets if propagate else [],
                )
                con.execute(
                    """UPDATE organization_access
                       SET state='canceled',decided_by=?,decided=?,revision=?
                       WHERE organization=? AND member=? AND state='proposed'""",
                    (owner_actor, time.time(), uuid4().hex,
                     organization["id"], member["id"]),
                )
                _revoke_links(con, organization_id, owner_actor,
                              member=member["id"], cause="member_suspended")
                con.execute(
                    "UPDATE organization SET revision=? WHERE id=?",
                    (uuid4().hex, organization["id"]),
                )
                _audit(con, organization_id, owner_actor,
                       "member_suspended", None, "member")
                con.commit()
        except sqlite3.Error:
            abort(503, "Could not suspend this member. Try again.")
        results = []
        if intent_id:
            try:
                results = _run_propagation(root, organization_id, intent_id)
            except sqlite3.Error:
                abort(503, "The member was suspended, but its audit events could not be recorded. Retry to finish recording them.")
        with closing(_connect(root)) as con:
            payload = _payload(con, root, workspace, True)
        if propagate:
            payload["propagation"] = results
        return jsonify(payload)

    @shell.post("/desktop/api/organization/members/<string:target>/reactivate")
    def reactivate_organization_member(target):
        same_origin(False)
        authorized()
        if root != workspace:
            abort(403, "Manage organization members from the primary workspace.")
        if not _database(root).is_file():
            abort(404)
        propagate = _propagate_flag()
        organization_id = owner_actor = member_id = None
        targets = []
        intent_id = None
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
                organization_id = organization["id"]
                owner_actor = "member:" + owner["id"]
                member_id = member["id"]
                if propagate:
                    targets = _member_link_targets(
                        con, organization_id, member_id,
                        revoked_causes=("member_suspended",),
                    )
                intent_id = _queue_propagation(
                    con, organization_id, member_id, "reactivate", owner_actor,
                    targets if propagate else [],
                )
                con.execute(
                    "UPDATE organization SET revision=? WHERE id=?",
                    (uuid4().hex, organization["id"]),
                )
                _audit(con, organization_id, owner_actor,
                       "member_reactivated", None, "member")
                con.commit()
        except sqlite3.Error:
            abort(503, "Could not reactivate this member. Try again.")
        results = []
        if intent_id:
            try:
                results = _run_propagation(root, organization_id, intent_id)
            except sqlite3.Error:
                abort(503, "The member was reactivated, but its audit events could not be recorded. Retry to finish recording them.")
        with closing(_connect(root)) as con:
            payload = _payload(con, root, workspace, True)
        if propagate:
            payload["propagation"] = results
        return jsonify(payload)

    @shell.delete("/desktop/api/organization/members/<string:target>")
    def remove_organization_member(target):
        same_origin(False)
        authorized()
        if root != workspace:
            abort(403, "Manage organization members from the primary workspace.")
        if not _database(root).is_file():
            abort(404)
        propagate = _propagate_flag()
        organization_id = owner_actor = member_id = None
        targets = []
        intent_id = None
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
                con.execute(
                    "DELETE FROM organization_session WHERE member=?", (member["id"],)
                )
                owner = _ensure_owner(con, organization, workspace)
                organization_id = organization["id"]
                owner_actor = "member:" + owner["id"]
                member_id = member["id"]
                if propagate:
                    targets = _member_link_targets(
                        con, organization_id, member_id,
                        revoked_causes=("member_suspended",),
                    )
                intent_id = _queue_propagation(
                    con, organization_id, member_id, "remove", owner_actor,
                    targets if propagate else [],
                )
                con.execute(
                    """UPDATE organization_access
                       SET state='canceled',decided_by=?,decided=?,revision=?
                       WHERE organization=? AND member=? AND state='proposed'""",
                    (owner_actor, time.time(), uuid4().hex,
                     organization["id"], member["id"]),
                )
                _revoke_links(con, organization_id, owner_actor,
                              member=member["id"], cause="member_removed")
                con.execute(
                    "UPDATE organization SET revision=? WHERE id=?",
                    (uuid4().hex, organization["id"]),
                )
                _audit(con, organization_id, owner_actor,
                       "member_removed", None, "member")
                con.commit()
        except sqlite3.Error:
            abort(503, "Could not remove this member. Try again.")
        results = []
        if intent_id:
            try:
                results = _run_propagation(root, organization_id, intent_id)
            except sqlite3.Error:
                abort(503, "The member was removed, but its audit events could not be recorded. Retry to finish recording them.")
        with closing(_connect(root)) as con:
            payload = _payload(con, root, workspace, True)
        if propagate:
            payload["propagation"] = results
        return jsonify(payload)

    @shell.post("/desktop/api/organization/members/<string:target>/workspace-role")
    def change_desktop_workspace_role(target):
        same_origin(False)
        authorized()
        if root != workspace:
            abort(403, "Manage organization members from the primary workspace.")
        if not _database(root).is_file():
            abort(404)
        body = request.get_json(silent=True)
        if not isinstance(body, dict):
            abort(400, "Choose an enrolled workspace and a workspace role.")
        workspace_id, role = body.get("workspace"), body.get("role")
        try:
            with closing(_connect(root)) as con:
                organization = _organization(con)
                if organization is None:
                    abort(404)
                member = _member(con, organization, target)
                if member["state"] != "active":
                    abort(409, "Only an active organization member can change a workspace role.")
                owner = _ensure_owner(con, organization, workspace)
                link = _workspace_role_target(con, organization, member, workspace_id)
                actor = "member:" + owner["id"]
                organization_id = organization["id"]
                member_id = member["id"]
                account_id = link["team_account"]
        except sqlite3.Error:
            abort(503, "Could not change this workspace role. Try again.")
        _change_organization_workspace_role(
            root, organization_id, actor, workspace_id, member_id, account_id, role,
        )
        with closing(_connect(root)) as con:
            return jsonify(_payload(con, root, workspace, True))

    return local_organization


def _register_link_surface(app, root, workspace, secure, same_origin, *,
                           team_api, team_base, member_api):
    """Register the explicit account-link API for one browser origin."""
    root = root.resolve()
    workspace = workspace.resolve()

    def secured():
        return secure() if secure is not None else request.is_secure

    def team_mutation():
        if not request.is_json or request.headers.get("X-CuePorch-Team") != "1":
            abort(403)
        same_origin(secured())
        body = request.get_json(silent=True)
        if not isinstance(body, dict):
            abort(400)
        return body

    @app.get(member_api)
    def organization_links():
        if not _database(root).is_file():
            abort(404)
        secure = secured()
        try:
            with closing(_connect(root)) as con:
                con.execute("BEGIN IMMEDIATE")
                organization = _anchor(con, workspace)
                member = _session_member(con, secure, organization["id"])
                if member is None:
                    con.rollback()
                    abort(401, "Sign in to the organization.")
                _expire_links(con, organization["id"])
                _revoke_unavailable_links(con, root, organization["id"])
                links = _member_link_rows(con, organization["id"], member["id"])
                con.commit()
        except sqlite3.Error:
            abort(503, "Could not read organization account links. Try again.")
        response = private(jsonify(links=links))
        response.headers["Referrer-Policy"] = "no-referrer"
        return response

    @app.post(member_api + "/<string:target>/cancel")
    def cancel_organization_link(target):
        if request.headers.get(MUTATION_HEADER) != "1":
            abort(403)
        same_origin(secured())
        if not _database(root).is_file():
            abort(404)
        secure = secured()
        try:
            with closing(_connect(root)) as con:
                con.execute("BEGIN IMMEDIATE")
                organization = _anchor(con, workspace)
                member = _session_member(con, secure, organization["id"])
                if member is None:
                    con.rollback()
                    abort(401, "Sign in to the organization.")
                link = _link_target(con, organization["id"], target)
                if link["member"] != member["id"]:
                    con.rollback()
                    abort(404)
                if link["state"] != "proposed":
                    con.rollback()
                    abort(409, "This account link is no longer waiting for approval.")
                _decide_link(con, organization["id"], link, "canceled",
                             "member:" + member["id"], "link_canceled")
                con.commit()
        except sqlite3.Error:
            abort(503, "Could not cancel this account link. Try again.")
        return private("", 204)

    @app.post(member_api + "/<string:target>/unlink")
    def unlink_organization_link(target):
        if request.headers.get(MUTATION_HEADER) != "1":
            abort(403)
        same_origin(secured())
        if not _database(root).is_file():
            abort(404)
        secure = secured()
        try:
            with closing(_connect(root)) as con:
                con.execute("BEGIN IMMEDIATE")
                organization = _anchor(con, workspace)
                member = _session_member(con, secure, organization["id"])
                if member is None:
                    con.rollback()
                    abort(401, "Sign in to the organization.")
                link = _link_target(con, organization["id"], target)
                if link["member"] != member["id"]:
                    con.rollback()
                    abort(404)
                if link["state"] != "active":
                    con.rollback()
                    abort(409, "This account link is not active.")
                _decide_link(con, organization["id"], link, "unlinked",
                             "member:" + member["id"], "link_unlinked")
                con.commit()
        except sqlite3.Error:
            abort(503, "Could not unlink this workspace account. Try again.")
        return private("", 204)

    @app.get(team_api)
    def team_organization_link():
        secure = secured()
        same_origin(secure)
        team = _team_session(workspace, secure)
        if not _database(root).is_file():
            abort(404)
        try:
            with closing(_connect(root)) as con:
                con.execute("BEGIN IMMEDIATE")
                organization = _organization(con)
                if organization is None:
                    con.rollback()
                    abort(404)
                _expire_links(con, organization["id"])
                identity = desktop_workspaces.workspace_identity(workspace)
                if identity is not None:
                    _revoke_unavailable_links(
                        con, root, organization["id"], workspace=identity["id"],
                    )
                current = (
                    _link_workspace(con, organization["id"], identity["id"])
                    if identity else None
                )
                member = _session_member(con, secure, organization["id"])
                own = None
                if member is not None and identity is not None and current is not None:
                    row = _link_latest(con, organization["id"], member["id"], identity["id"])
                    if row is not None:
                        own = _link_payload(row, current["name"])
                approvals = []
                if team["role"] == "owner" and identity is not None:
                    for row in _workspace_link_rows(con, organization["id"], identity["id"]):
                        account = _team_account_row(workspace, row["team_account"])
                        approvals.append(dict(
                            _link_payload(row, row["workspace_name"] or "Workspace"),
                            member=row["member_name"],
                            account=dict(
                                id=row["team_account"],
                                name=account["name"] if account is not None else "",
                                email=account["email"] if account is not None else "",
                                available=bool(account is not None and account["removed"] is None),
                            ),
                        ))
                con.commit()
        except sqlite3.Error:
            abort(503, "Could not read organization account links. Try again.")
        response = private(jsonify(
            workspace=dict(
                id=identity["id"] if identity else None,
                name=current["name"] if current else _stored_name(workspace),
                revision=current["revision"] if current else "",
                enrolled=current is not None,
            ),
            account=dict(id=team["id"], name=team["name"], email=team["email"]),
            organization=dict(name=organization["name"]) if member is not None else None,
            member=dict(id=member["id"], name=member["name"]) if member is not None else None,
            owner=team["role"] == "owner",
            link=own,
            approvals=approvals,
        ))
        response.headers["Referrer-Policy"] = "no-referrer"
        return response

    @app.post(team_api)
    def propose_team_organization_link():
        secure = secured()
        body = team_mutation()
        team = _team_session(workspace, secure)
        revision = body.get("revision")
        if body.get("confirm") is not True or not isinstance(revision, str):
            abort(400, "Reload the workspace and confirm the account link.")
        identity = desktop_workspaces.workspace_identity(workspace)
        if identity is None:
            abort(409, "Restore this workspace's workspace.json before linking an account.")
        if not _database(root).is_file():
            abort(404)
        try:
            with closing(_connect(root)) as con:
                con.execute("BEGIN IMMEDIATE")
                organization = _organization(con)
                if organization is None:
                    con.rollback()
                    abort(404)
                current = _link_workspace(con, organization["id"], identity["id"])
                if current is None:
                    con.rollback()
                    abort(403, "This workspace is not enrolled in the organization.")
                if current["revision"] != revision:
                    con.rollback()
                    abort(409, "This workspace's enrollment changed. Reload before linking an account.")
                member = _session_member(con, secure, organization["id"])
                if member is None:
                    con.rollback()
                    abort(401, "Sign in to the organization first, then try again.")
                _expire_links(con, organization["id"])
                existing = _link_open(con, organization["id"], member["id"], identity["id"])
                if existing is not None:
                    con.rollback()
                    abort(409, "This organization member already has a pending or active link to this workspace.")
                used = con.execute(
                    """SELECT 1 FROM organization_link
                       WHERE organization=? AND workspace=? AND team_account=?
                         AND state='active'""",
                    (organization["id"], identity["id"], team["id"]),
                ).fetchone()
                if used is not None:
                    con.rollback()
                    abort(409, "This workspace account is already linked to another organization member.")
                identifier = uuid4().hex
                now = time.time()
                con.execute(
                    """INSERT INTO organization_link
                       (id,organization,member,workspace,team_account,state,
                        workspace_revision,requested,expires,decided,decided_by,revision)
                       VALUES(?,?,?,?,?,'proposed',?,?,?,NULL,'',?)""",
                    (identifier, organization["id"], member["id"], identity["id"],
                     team["id"], current["revision"], now, now + LINK_SECONDS,
                     uuid4().hex),
                )
                _audit(con, organization["id"], "member:" + member["id"],
                       "link_proposed", identity["id"], team["id"])
                con.commit()
                row = con.execute(
                    "SELECT * FROM organization_link WHERE id=?", (identifier,)
                ).fetchone()
        except sqlite3.IntegrityError:
            abort(409, "This account link already exists or conflicts with another link.")
        except sqlite3.Error:
            abort(503, "Could not prepare this account link. Try again.")
        response = private(jsonify(link=_link_payload(row, current["name"])), 201)
        response.headers["Referrer-Policy"] = "no-referrer"
        return response

    @app.post(team_base + "/<string:target>/approve")
    def approve_team_organization_link(target):
        secure = secured()
        body = team_mutation()
        team = _team_session(workspace, secure)
        if team["role"] != "owner":
            abort(403, "Only the workspace Owner can approve an organization account link.")
        revision = body.get("revision")
        if body.get("confirm") is not True or not isinstance(revision, str):
            abort(400, "Reload the account link and confirm the approval.")
        identity = desktop_workspaces.workspace_identity(workspace)
        if identity is None:
            abort(409, "Restore this workspace's workspace.json before approving an account link.")
        if not _database(root).is_file():
            abort(404)
        try:
            with closing(_connect(root)) as con:
                con.execute("BEGIN IMMEDIATE")
                organization = _organization(con)
                if organization is None:
                    con.rollback()
                    abort(404)
                _expire_links(con, organization["id"])
                link = _link_target(con, organization["id"], target)
                if link["workspace"] != identity["id"]:
                    con.rollback()
                    abort(403, "Only the destination workspace can approve this account link.")
                if link["state"] != "proposed":
                    con.rollback()
                    abort(409, "This account link is no longer waiting for approval.")
                if link["revision"] != revision:
                    con.rollback()
                    abort(409, "This account link changed. Reload before approving it.")
                current = _link_workspace(con, organization["id"], identity["id"])
                if current is None or current["revision"] != link["workspace_revision"]:
                    _decide_link(con, organization["id"], link, "revoked",
                                 "team:" + team["id"], "link_revoked", cause="workspace_changed")
                    con.commit()
                    abort(409, "This workspace's enrollment changed. The account link was revoked.")
                member = con.execute(
                    "SELECT state FROM organization_member WHERE organization=? AND id=?",
                    (organization["id"], link["member"]),
                ).fetchone()
                if member is None or member["state"] != "active":
                    _decide_link(con, organization["id"], link, "revoked",
                                 "team:" + team["id"], "link_revoked", cause="member_inactive")
                    con.commit()
                    abort(409, "The organization member is no longer active. The account link was revoked.")
                account = _team_account_row(workspace, link["team_account"])
                if account is None or account["removed"] is not None:
                    _decide_link(con, organization["id"], link, "revoked",
                                 "team:" + team["id"], "link_revoked", cause="account_unavailable")
                    con.commit()
                    abort(409, "The workspace account is no longer available. The account link was revoked.")
                used = con.execute(
                    """SELECT 1 FROM organization_link
                       WHERE organization=? AND workspace=? AND team_account=?
                         AND state='active' AND id<>?""",
                    (organization["id"], identity["id"], link["team_account"], link["id"]),
                ).fetchone()
                if used is not None:
                    con.rollback()
                    abort(409, "This workspace account is already linked to another organization member.")
                _decide_link(con, organization["id"], link, "active",
                             "team:" + team["id"], "link_approved")
                con.commit()
                row = con.execute(
                    "SELECT * FROM organization_link WHERE id=?", (link["id"],)
                ).fetchone()
        except sqlite3.Error:
            abort(503, "Could not approve this account link. Try again.")
        response = private(jsonify(link=_link_payload(row, current["name"])))
        response.headers["Referrer-Policy"] = "no-referrer"
        return response

    @app.post(team_base + "/<string:target>/decline")
    def decline_team_organization_link(target):
        secure = secured()
        body = team_mutation()
        team = _team_session(workspace, secure)
        if team["role"] != "owner":
            abort(403, "Only the workspace Owner can decline an organization account link.")
        revision = body.get("revision")
        if body.get("confirm") is not True or not isinstance(revision, str):
            abort(400, "Reload the account link and confirm the decline.")
        identity = desktop_workspaces.workspace_identity(workspace)
        if identity is None:
            abort(409, "This workspace identity is unavailable.")
        if not _database(root).is_file():
            abort(404)
        try:
            with closing(_connect(root)) as con:
                con.execute("BEGIN IMMEDIATE")
                organization = _organization(con)
                if organization is None:
                    con.rollback()
                    abort(404)
                _expire_links(con, organization["id"])
                link = _link_target(con, organization["id"], target)
                if link["workspace"] != identity["id"]:
                    con.rollback()
                    abort(403, "Only the destination workspace can decline this account link.")
                if link["state"] != "proposed":
                    con.rollback()
                    abort(409, "This account link is no longer waiting for approval.")
                if link["revision"] != revision:
                    con.rollback()
                    abort(409, "This account link changed. Reload before declining it.")
                _decide_link(con, organization["id"], link, "declined",
                             "team:" + team["id"], "link_declined")
                con.commit()
        except sqlite3.Error:
            abort(503, "Could not decline this account link. Try again.")
        return private("", 204)

    @app.post(team_base + "/<string:target>/cancel")
    def cancel_team_organization_link(target):
        secure = secured()
        body = team_mutation()
        team = _team_session(workspace, secure)
        revision = body.get("revision")
        if body.get("confirm") is not True or not isinstance(revision, str):
            abort(400, "Reload the account link and confirm the cancellation.")
        identity = desktop_workspaces.workspace_identity(workspace)
        if identity is None:
            abort(409, "This workspace identity is unavailable.")
        if not _database(root).is_file():
            abort(404)
        try:
            with closing(_connect(root)) as con:
                con.execute("BEGIN IMMEDIATE")
                organization = _organization(con)
                if organization is None:
                    con.rollback()
                    abort(404)
                _expire_links(con, organization["id"])
                link = _link_target(con, organization["id"], target)
                if link["workspace"] != identity["id"]:
                    con.rollback()
                    abort(403, "Only the destination workspace can cancel this account link.")
                if link["team_account"] != team["id"] and team["role"] != "owner":
                    con.rollback()
                    abort(403, "Only the linked workspace account or the workspace Owner can cancel this link.")
                if link["state"] != "proposed":
                    con.rollback()
                    abort(409, "This account link is no longer waiting for approval.")
                if link["revision"] != revision:
                    con.rollback()
                    abort(409, "This account link changed. Reload before canceling it.")
                _decide_link(con, organization["id"], link, "canceled",
                             "team:" + team["id"], "link_canceled")
                con.commit()
        except sqlite3.Error:
            abort(503, "Could not cancel this account link. Try again.")
        return private("", 204)

    @app.post(team_base + "/<string:target>/unlink")
    def unlink_team_organization_link(target):
        secure = secured()
        body = team_mutation()
        team = _team_session(workspace, secure)
        revision = body.get("revision")
        if body.get("confirm") is not True or not isinstance(revision, str):
            abort(400, "Reload the account link and confirm the unlink.")
        identity = desktop_workspaces.workspace_identity(workspace)
        if identity is None:
            abort(409, "This workspace identity is unavailable.")
        if not _database(root).is_file():
            abort(404)
        try:
            with closing(_connect(root)) as con:
                con.execute("BEGIN IMMEDIATE")
                organization = _organization(con)
                if organization is None:
                    con.rollback()
                    abort(404)
                link = _link_target(con, organization["id"], target)
                if link["workspace"] != identity["id"]:
                    con.rollback()
                    abort(403, "Only the destination workspace can unlink this account.")
                if link["team_account"] != team["id"] and team["role"] != "owner":
                    con.rollback()
                    abort(403, "Only the linked workspace account or the workspace Owner can unlink this account.")
                if link["state"] != "active":
                    con.rollback()
                    abort(409, "This account link is not active.")
                if link["revision"] != revision:
                    con.rollback()
                    abort(409, "This account link changed. Reload before unlinking it.")
                _decide_link(con, organization["id"], link, "unlinked",
                             "team:" + team["id"], "link_unlinked")
                con.commit()
        except sqlite3.Error:
            abort(503, "Could not unlink this workspace account. Try again.")
        return private("", 204)
def register_claim(app, root, same_origin, workspace, *, secure=None,
                   links=True, remote=False, shared_peer=True):
    """Register the copied claim and organization sign-in pages on the anchor.

    The desktop shell supplies no ``secure`` callback and keeps its loopback
    behavior. The operator's server passes ``secure=secure_site(origin)`` and
    registers the explicit account-link API separately on its configured
    origin. Organization-derived grants remain a separate desktop-only surface.
    """
    root = root.resolve()
    workspace = workspace.resolve()
    dummy = generate_password_hash(secrets.token_urlsafe(24))

    if links:
        @app.context_processor
        def claim_page_navigation():
            """Offer the identity page only while its destination can serve."""
            return {
                "organization_identity_available": _claim_pages_available(root, workspace),
            }

    def secured():
        return secure() if secure is not None else request.is_secure

    def page(name):
        response = make_response(render_template(
            name, remote=remote, organization_links_available=links,
        ))
        response.headers["Cache-Control"] = "no-store"
        response.headers["Content-Security-Policy"] = "frame-ancestors 'none'"
        response.headers["Referrer-Policy"] = "no-referrer"
        response.headers["X-Frame-Options"] = "DENY"
        return response

    def mutation():
        if not request.is_json or request.headers.get(MUTATION_HEADER) != "1":
            abort(403)
        same_origin(secured())
        body = request.get_json(silent=True)
        if not isinstance(body, dict):
            abort(400)
        return body

    if not links:
        link_paths = (
            "/team/organization-link",
            "/api/organization/links",
            "/api/team/organization-link",
            "/api/team/organization-links",
        )

        @app.before_request
        def organization_links_absent():
            if any(request.path == path or request.path.startswith(path + "/")
                   for path in link_paths):
                abort(404)

    @app.get("/organization/join")
    def organization_join_page():
        if secure is not None:
            secure()
        if not _database(root).is_file():
            abort(404)
        with closing(_connect(root)) as con:
            _anchor(con, workspace)
        return page("organization_join.html")

    @app.get("/organization")
    def organization_member_page():
        if secure is not None:
            secure()
        if not _database(root).is_file():
            abort(404)
        with closing(_connect(root)) as con:
            _anchor(con, workspace)
        return page("organization_member.html")

    if links:
        @app.get("/team/organization-link")
        def organization_link_page():
            if secure is not None:
                secure()
            if not _claim_pages_available(root, workspace):
                abort(404)
            return page("organization_link.html")

    @app.post("/api/organization/join")
    def organization_join():
        same_origin(secured())
        body = request.get_json(silent=True)
        if not isinstance(body, dict):
            abort(400)
        token = body.get("token")
        if not isinstance(token, str) or TOKEN.fullmatch(token) is None:
            abort(400, "Open the organization invitation again.")
        login = _login(body)
        entered = password(body, new=True)
        if not _database(root).is_file():
            abort(404)
        digest = _token_hash(token)
        now = time.time()
        try:
            with closing(_connect(root)) as con:
                con.execute("BEGIN IMMEDIATE")
                _anchor(con, workspace)
                invitation = con.execute(
                    """SELECT i.id AS invitation_id,i.organization,i.member,
                              i.expires,i.purpose,i.reset AS invitation_reset,
                              m.state AS member_state,
                              m.name AS member_name,m.role AS member_role,
                              m.password_hash AS member_password,
                              o.name AS organization_name
                       FROM organization_invitation i
                       JOIN organization_member m ON m.id=i.member
                       JOIN organization o ON o.id=i.organization
                       WHERE i.token_hash=?""",
                    (digest,),
                ).fetchone()
                if invitation is None or invitation["expires"] <= now:
                    con.rollback()
                    abort(404)
                if invitation["purpose"] == "credential":
                    if invitation["member_state"] != "active":
                        con.rollback()
                        abort(409, "Only active members can set up organization sign-in.")
                    if invitation["invitation_reset"]:
                        if (
                            invitation["member_role"] == "owner"
                            or not invitation["member_password"]
                        ):
                            con.rollback()
                            abort(404)
                    elif invitation["member_password"]:
                        con.rollback()
                        abort(409, "Organization sign-in is already set up for this member.")
                    name = invitation["member_name"]
                else:
                    if (
                        invitation["purpose"] != "claim"
                        or invitation["member_state"] != "invited"
                        or invitation["member_role"] == "owner"
                    ):
                        con.rollback()
                        abort(404)
                    name = _member_name(body)
                encoded = generate_password_hash(entered)
                if invitation["purpose"] == "credential":
                    con.execute(
                        """UPDATE organization_member
                           SET login=?,password_hash=?,revision=?
                           WHERE organization=? AND id=?""",
                        (login, encoded, uuid4().hex, invitation["organization"],
                         invitation["member"]),
                    )
                else:
                    con.execute(
                        """UPDATE organization_member
                           SET name=?,login=?,password_hash=?,state='active',
                               joined=?,removed=NULL,revision=?
                           WHERE organization=? AND id=?""",
                        (name, login, encoded, now, uuid4().hex,
                         invitation["organization"], invitation["member"]),
                    )
                con.execute(
                    "DELETE FROM organization_invitation WHERE id=?",
                    (invitation["invitation_id"],),
                )
                con.execute(
                    "DELETE FROM organization_session WHERE member=?",
                    (invitation["member"],),
                )
                con.execute(
                    "UPDATE organization SET revision=? WHERE id=?",
                    (uuid4().hex, invitation["organization"]),
                )
                _audit(
                    con, invitation["organization"], "member:" + invitation["member"],
                    ("sign_in_reset" if invitation["invitation_reset"]
                     else "sign_in_setup")
                    if invitation["purpose"] == "credential"
                    else "invitation_claimed",
                    None, "member",
                )
                con.commit()
        except sqlite3.IntegrityError:
            abort(409, "That sign-in name is already in use.")
        except sqlite3.Error:
            abort(503, "Could not claim this invitation. Try again.")
        response = private(jsonify(dict(
            organization=invitation["organization_name"],
            member=dict(id=invitation["member"], name=name,
                        role=invitation["member_role"], state="active"),
        )))
        response.headers["Referrer-Policy"] = "no-referrer"
        return response

    @app.post("/api/organization/session")
    def organization_session():
        body = mutation()
        login = _login(body)
        entered = password(body)
        if not _database(root).is_file():
            abort(404)
        try:
            with closing(_connect(root)) as con:
                con.execute("BEGIN IMMEDIATE")
                organization = _anchor(con, workspace)
                _limit(con, login, shared_peer=shared_peer)
                row = con.execute(
                    """SELECT * FROM organization_member
                       WHERE organization=? AND login=? AND state<>'removed'""",
                    (organization["id"], login),
                ).fetchone()
                valid = (
                    row is not None
                    and row["state"] == "active"
                    and bool(row["password_hash"])
                    and check_password_hash(row["password_hash"] or dummy, entered)
                )
                if not valid:
                    _failed(con, login, shared_peer=shared_peer)
                    con.commit()
                    abort(401, "That sign-in name and password do not match an active member.")
                now = time.time()
                token = secrets.token_urlsafe(32)
                con.execute(
                    "DELETE FROM organization_session WHERE expires<=? OR last_active<=?",
                    (now, now - IDLE_SECONDS),
                )
                con.execute(
                    """INSERT INTO organization_session(token_hash,member,expires,last_active)
                       VALUES(?,?,?,?)""",
                    (_token_hash(token), row["id"], now + SESSION_SECONDS, now),
                )
                con.commit()
        except sqlite3.Error:
            abort(503, "Could not sign in to the organization. Try again.")
        response = private(jsonify(dict(
            organization=dict(name=organization["name"]),
            member=_member_payload(row),
        )))
        set_session_cookie(
            response, _organization_cookie(secured()),
            secured(), SESSION_SECONDS, token,
        )
        response.headers["Referrer-Policy"] = "no-referrer"
        return response

    @app.delete("/api/organization/session")
    def organization_sign_out():
        if request.headers.get(MUTATION_HEADER) != "1":
            abort(403)
        same_origin(secured())
        if not _database(root).is_file():
            abort(404)
        secure = secured()
        digest = cookie_session(_organization_cookie(secure))
        try:
            with closing(_connect(root)) as con:
                con.execute("BEGIN IMMEDIATE")
                _anchor(con, workspace)
                if digest:
                    con.execute(
                        "DELETE FROM organization_session WHERE token_hash=?", (digest,)
                    )
                con.commit()
        except sqlite3.Error:
            abort(503, "Could not sign out of the organization. Try again.")
        response = private("", 204)
        set_session_cookie(
            response, _organization_cookie(secure), secure, 0, None,
        )
        response.headers["Referrer-Policy"] = "no-referrer"
        return response

    @app.get("/api/organization/me")
    def organization_me():
        if not _database(root).is_file():
            abort(404)
        secure = secured()
        try:
            with closing(_connect(root)) as con:
                con.execute("BEGIN IMMEDIATE")
                organization = _anchor(con, workspace)
                member = _session_member(con, secure, organization["id"])
                con.commit()
        except sqlite3.Error:
            abort(503, "Could not read this organization membership. Try again.")
        if member is None:
            abort(401, "Sign in to the organization.")
        response = private(jsonify(dict(
            organization=dict(name=organization["name"]),
            member=_member_payload(member),
        )))
        response.headers["Referrer-Policy"] = "no-referrer"
        return response

    if links:
        _register_link_surface(
            app, root, workspace, secure, same_origin,
            team_api="/api/team/organization-link",
            team_base="/api/team/organization-links",
            member_api="/api/organization/links",
        )


def register_server(app, tx, origin, collection, member, brand, same_origin,
                    title_for, team_works):
    """Register the Owner roster, member claim and account-grant pages.

    Routes exist only when the operator configured a canonical HTTPS origin.
    Without it, nothing is mounted and the navigation entry stays hidden. The
    desktop operator credential and /desktop handlers are never accepted here.
    """
    try:
        parts = urlsplit(origin) if isinstance(origin, str) else None
        port = parts.port if parts is not None else None
    except ValueError:
        return False
    if (
        parts is None
        or parts.scheme != "https"
        or not parts.hostname
        or parts.path not in ("", "/")
        or parts.username
        or parts.password
        or parts.fragment
        or parts.query
    ):
        return False
    host = parts.hostname
    if ":" in host:
        host = "[" + host + "]"
    expected_host = host + (":" + str(port) if port and port != 443 else "")
    origin = "https://" + expected_host
    workspace = collection.resolve().parent
    root = _organization_root(collection)
    expected_host = urlsplit(origin).netloc

    def secure():
        # The public address comes from configuration. A request that arrives
        # under another Host is not this server's configured origin.
        if request.host != expected_host:
            abort(403, "Open CuePorch using its configured HTTPS address.")
        return secure_site(origin)

    team_header = "X-CuePorch-Team"

    register_claim(
        app, root, same_origin, workspace,
        secure=secure, links=False, remote=True, shared_peer=False,
    )

    @app.get("/team/account-link")
    def account_link_page():
        secure()
        if not _claim_pages_available(root, workspace):
            abort(404)
        response = private(render_template(
            "organization_link.html", remote=True,
            organization_links_available=False,
            link_api="/api/team/account-link",
            link_base="/api/team/account-links/",
            grant_api="/api/team/account-grants",
        ))
        response.headers["X-Frame-Options"] = "DENY"
        response.headers["Referrer-Policy"] = "no-referrer"
        return response

    # Only the explicit account-link and account-grant APIs are mounted here.
    # The desktop link and organization-grant paths stay excluded.
    _register_link_surface(
        app, root, workspace, secure, same_origin,
        team_api="/api/team/account-link",
        team_base="/api/team/account-links",
        member_api="/api/organization/account-links",
    )

    # Avoid the organization_access -> organization import cycle. The desktop
    # grant API stays absent on this surface; the server uses its own path and
    # the same live-link, private-work and exact-revision checks.
    from organization_access import register as register_grants
    register_grants(
        app, tx, origin, collection, title_for, member, team_works,
        secure=secure, team_api="/api/team/account-grants",
    )

    def owner(con, secured):
        actor = member(con, secured)
        if actor is None:
            abort(401, "Sign in to your workspace account first.")
        if actor["role"] != "owner":
            abort(403, "Only this workspace Owner can manage organization members.")
        return actor

    def anchor(con):
        identity = desktop_workspaces.workspace_identity(workspace)
        if identity is None:
            abort(409, "This server has no stable workspace identity. Restart the server to create it.")
        organization = _organization(con)
        if organization is None:
            abort(409, "Create the organization from this page first.")
        if organization["anchor_workspace"] != identity["id"]:
            abort(409, "This workspace identity does not match the organization anchor.")
        return identity, organization

    def snapshot():
        identity = desktop_workspaces.workspace_identity(workspace)
        organization = None
        if _database(root).is_file():
            with closing(_connect(root)) as con:
                organization = _organization(con)
        current = dict(
            id=identity["id"] if identity else None,
            name=_stored_name(workspace) or "This workspace",
            enrolled=False,
        )
        if organization is None:
            return dict(
                workspace=current,
                can_create=identity is not None,
                organization=None,
                members=[],
                workspace_accounts=[],
            )
        if identity is None or organization["anchor_workspace"] != identity["id"]:
            return dict(
                workspace=current,
                can_create=False,
                organization=dict(
                    id=organization["id"], name=organization["name"],
                    revision=organization["revision"], created=organization["created"],
                ),
                members=[],
                workspace_accounts=[],
                mismatch=True,
            )
        with closing(_connect(root)) as con:
            enrolled = con.execute(
                """SELECT 1 FROM organization_workspace
                   WHERE organization=? AND workspace=? AND state='active'""",
                (organization["id"], identity["id"]),
            ).fetchone() is not None
            members = _members(con, organization["id"])
            workspace_accounts = _workspace_accounts_payload(root, con, organization["id"])
        return dict(
            workspace=dict(current, enrolled=enrolled),
            can_create=False,
            organization=dict(
                id=organization["id"], name=organization["name"],
                revision=organization["revision"], created=organization["created"],
            ),
            members=members,
            workspace_accounts=workspace_accounts,
        )

    @app.get("/team/organization")
    def organization_members_page():
        secured = secure()
        with tx() as con:
            owner(con, secured)
        return private(render_template(
            "organization_admin.html", brand=brand(), manager_session=True,
            active="/team/organization",
        ))

    @app.get("/api/team/organization")
    def server_organization():
        secured = secure()
        same_origin(secured)
        with tx() as con:
            owner(con, secured)
        if _database(root).is_file():
            try:
                _retry_pending_organization_work(root)
            except sqlite3.Error:
                abort(503, "Could not record pending organization audit events. Try again.")
        with tx() as con:
            owner(con, secured)
            return private(jsonify(snapshot()))

    @app.post("/api/team/organization")
    def create_server_organization():
        secured = secure()
        body = json_mutation(secured, team_header)
        with tx() as con:
            actor = owner(con, secured)
        name = _name(body)
        if _database(root).is_file():
            with closing(_connect(root)) as con:
                if _organization(con) is not None:
                    abort(409, "A local organization already exists for this workspace.")
        identity = desktop_workspaces.workspace_identity(workspace, create=True)
        if identity is None:
            abort(409, "This server has no stable workspace identity. Restart the server to create it.")
        now = time.time()
        try:
            with closing(_connect(root)) as con:
                con.execute("BEGIN IMMEDIATE")
                if _organization(con) is not None:
                    con.rollback()
                    abort(409, "A local organization already exists for this workspace.")
                label = _stored_name(workspace) or name
                identifier = uuid4().hex
                audit_actor = "team:" + actor["id"]
                con.execute(
                    """INSERT INTO organization
                       (id,name,anchor_workspace,state,revision,created,created_by)
                       VALUES(?,?,?,'active',?,?,?)""",
                    (identifier, name, identity["id"], uuid4().hex, now, audit_actor),
                )
                con.execute(
                    """INSERT INTO organization_workspace
                       (organization,workspace,name,enrolled,state,revision)
                       VALUES(?,?,?,?,'active',?)""",
                    (identifier, identity["id"], label, now, uuid4().hex),
                )
                con.execute(
                    """INSERT INTO organization_member
                       (id,organization,name,role,state,joined,removed,revision)
                       VALUES(?,?,?,'owner','active',?,NULL,?)""",
                    (uuid4().hex, identifier, label, now, uuid4().hex),
                )
                _audit(con, identifier, audit_actor, "organization_created",
                       identity["id"], name)
                _audit(con, identifier, audit_actor, "workspace_enrolled", identity["id"])
                _audit(con, identifier, audit_actor, "owner_registered", None, "owner")
                con.commit()
        except sqlite3.IntegrityError:
            abort(409, "A local organization already exists for this workspace.")
        except sqlite3.Error:
            abort(503, "Could not save the organization directory. Try again.")
        try:
            os.chmod(_database(root), 0o600)
        except OSError:
            pass
        with closing(_connect(root)) as con:
            return private(jsonify(snapshot()), 201)

    @app.post("/api/team/organization/members")
    def invite_server_organization_member():
        secured = secure()
        body = json_mutation(secured, team_header)
        with tx() as con:
            actor = owner(con, secured)
        if body.get("role", "member") != "member":
            abort(400, "Organization invitations are for members only.")
        name = _member_name(body)
        token = secrets.token_urlsafe(32)
        now = time.time()
        expires = now + INVITE_SECONDS
        try:
            with closing(_connect(root)) as con:
                con.execute("BEGIN IMMEDIATE")
                identity, organization = anchor(con)
                owner_row = _ensure_owner(con, organization, workspace)
                record = uuid4().hex
                con.execute(
                    """INSERT INTO organization_member
                       (id,organization,name,role,state,joined,removed,revision)
                       VALUES(?,?,?,'member','invited',NULL,NULL,?)""",
                    (record, organization["id"], name, uuid4().hex),
                )
                con.execute(
                    """INSERT INTO organization_invitation
                       (id,organization,member,token_hash,expires,invited_by,created,purpose)
                       VALUES(?,?,?,?,?,?,?,'claim')""",
                    (uuid4().hex, organization["id"], record, _token_hash(token),
                     expires, owner_row["id"], now),
                )
                con.execute(
                    "UPDATE organization SET revision=? WHERE id=?",
                    (uuid4().hex, organization["id"]),
                )
                _audit(con, organization["id"], "team:" + actor["id"],
                       "member_invited", identity["id"], "member")
                con.commit()
                invited = con.execute(
                    "SELECT * FROM organization_member WHERE id=?", (record,)
                ).fetchone()
        except sqlite3.IntegrityError:
            abort(409, "This member invitation already exists.")
        except sqlite3.Error:
            abort(503, "Could not invite this member. Try again.")
        return private(jsonify(_invitation_response(invited, token, base=origin)), 201)

    @app.post("/api/team/organization/members/<string:target>/invite")
    def resend_server_organization_invitation(target):
        secured = secure()
        json_mutation(secured, team_header)
        with tx() as con:
            actor = owner(con, secured)
        token = secrets.token_urlsafe(32)
        now = time.time()
        try:
            with closing(_connect(root)) as con:
                con.execute("BEGIN IMMEDIATE")
                identity, organization = anchor(con)
                row = _member(con, organization, target)
                if row["role"] == "owner":
                    con.rollback()
                    abort(409, "The organization owner cannot be invited.")
                if row["state"] != "invited":
                    con.rollback()
                    abort(409, "Only pending invitations can be resent.")
                owner_row = _ensure_owner(con, organization, workspace)
                con.execute(
                    """INSERT INTO organization_invitation
                       (id,organization,member,token_hash,expires,invited_by,created,purpose)
                       VALUES(?,?,?,?,?,?,?,'claim')
                       ON CONFLICT(organization,member) DO UPDATE SET
                       id=excluded.id,token_hash=excluded.token_hash,
                       expires=excluded.expires,invited_by=excluded.invited_by,
                       created=excluded.created,purpose='claim',reset=0""",
                    (uuid4().hex, organization["id"], row["id"],
                     _token_hash(token), now + INVITE_SECONDS, owner_row["id"], now),
                )
                con.execute(
                    "UPDATE organization SET revision=? WHERE id=?",
                    (uuid4().hex, organization["id"]),
                )
                _audit(con, organization["id"], "team:" + actor["id"],
                       "invitation_resent", identity["id"], "member")
                con.commit()
        except sqlite3.Error:
            abort(503, "Could not resend this invitation. Try again.")
        with closing(_connect(root)) as con:
            organization = _anchor(con, workspace)
            invited = _member(con, organization, target)
        return private(jsonify(_invitation_response(invited, token, base=origin)))

    @app.post("/api/team/organization/members/<string:target>/suspend")
    def suspend_server_organization_member(target):
        secured = secure()
        body = json_mutation(secured, team_header)
        propagate = _propagate_value(body)
        with tx() as con:
            actor = owner(con, secured)
        actor_name = "team:" + actor["id"]
        organization_id = member_id = None
        targets = []
        intent_id = None
        try:
            with closing(_connect(root)) as con:
                con.execute("BEGIN IMMEDIATE")
                identity, organization = anchor(con)
                row = _member(con, organization, target)
                if row["role"] == "owner":
                    con.rollback()
                    abort(409, "The organization owner cannot be suspended.")
                if row["state"] != "active":
                    con.rollback()
                    abort(409, "Only active members can be suspended.")
                organization_id = organization["id"]
                member_id = row["id"]
                if propagate:
                    targets = _member_link_targets(con, organization_id, member_id)
                intent_id = _queue_propagation(
                    con, organization_id, member_id, "suspend", actor_name,
                    targets if propagate else [],
                )
                con.execute(
                    """UPDATE organization_member
                       SET state='suspended',revision=?
                       WHERE organization=? AND id=?""",
                    (uuid4().hex, organization["id"], row["id"]),
                )
                _revoke_member_authority(
                    con, organization["id"], row["id"], actor_name, cause="member_suspended",
                )
                con.execute(
                    "UPDATE organization SET revision=? WHERE id=?",
                    (uuid4().hex, organization["id"]),
                )
                _audit(con, organization["id"], actor_name,
                       "member_suspended", identity["id"], "member")
                con.commit()
        except sqlite3.Error:
            abort(503, "Could not suspend this member. Try again.")
        results = []
        if intent_id:
            try:
                results = _run_propagation(root, organization_id, intent_id)
            except sqlite3.Error:
                abort(503, "The member was suspended, but its audit events could not be recorded. Retry to finish recording them.")
        payload = snapshot()
        if propagate:
            payload["propagation"] = results
        return private(jsonify(payload))

    @app.post("/api/team/organization/members/<string:target>/reactivate")
    def reactivate_server_organization_member(target):
        secured = secure()
        body = json_mutation(secured, team_header)
        propagate = _propagate_value(body)
        with tx() as con:
            actor = owner(con, secured)
        actor_name = "team:" + actor["id"]
        organization_id = member_id = None
        targets = []
        intent_id = None
        try:
            with closing(_connect(root)) as con:
                con.execute("BEGIN IMMEDIATE")
                identity, organization = anchor(con)
                row = _member(con, organization, target)
                if row["role"] == "owner":
                    con.rollback()
                    abort(409, "The organization owner is already active.")
                if row["state"] != "suspended":
                    con.rollback()
                    abort(409, "Only suspended members can be reactivated.")
                organization_id = organization["id"]
                member_id = row["id"]
                if propagate:
                    targets = _member_link_targets(
                        con, organization_id, member_id,
                        revoked_causes=("member_suspended",),
                    )
                intent_id = _queue_propagation(
                    con, organization_id, member_id, "reactivate", actor_name,
                    targets if propagate else [],
                )
                con.execute(
                    """UPDATE organization_member
                       SET state='active',revision=?
                       WHERE organization=? AND id=?""",
                    (uuid4().hex, organization["id"], row["id"]),
                )
                _ensure_owner(con, organization, workspace)
                con.execute(
                    "UPDATE organization SET revision=? WHERE id=?",
                    (uuid4().hex, organization["id"]),
                )
                _audit(con, organization["id"], actor_name,
                       "member_reactivated", identity["id"], "member")
                con.commit()
        except sqlite3.Error:
            abort(503, "Could not reactivate this member. Try again.")
        results = []
        if intent_id:
            try:
                results = _run_propagation(root, organization_id, intent_id)
            except sqlite3.Error:
                abort(503, "The member was reactivated, but its audit events could not be recorded. Retry to finish recording them.")
        payload = snapshot()
        if propagate:
            payload["propagation"] = results
        return private(jsonify(payload))

    @app.post("/api/team/organization/members/<string:target>/sign-in/reset")
    def reset_server_organization_sign_in(target):
        secured = secure()
        json_mutation(secured, team_header)
        with tx() as con:
            actor = owner(con, secured)
        token = secrets.token_urlsafe(32)
        try:
            with closing(_connect(root)) as con:
                con.execute("BEGIN IMMEDIATE")
                identity, organization = anchor(con)
                row = _member(con, organization, target)
                if row["role"] == "owner":
                    con.rollback()
                    abort(409, "The organization owner cannot reset sign-in here.")
                if row["state"] != "active":
                    con.rollback()
                    abort(409, "Only active members can reset organization sign-in.")
                if not row["password_hash"]:
                    con.rollback()
                    abort(409, "Organization sign-in is not set up for this member.")
                owner_row = _ensure_owner(con, organization, workspace)
                _store_sign_in_reset(con, organization, row, owner_row, token)
                _audit(con, organization["id"], "team:" + actor["id"],
                       "sign_in_reset_issued", identity["id"], "member")
                con.commit()
        except sqlite3.Error:
            abort(503, "Could not prepare organization sign-in reset. Try again.")
        with closing(_connect(root)) as con:
            organization = _anchor(con, workspace)
            row = _member(con, organization, target)
        return private(jsonify(
            _invitation_response(row, token, "credential", reset=True, base=origin)
        ))

    @app.delete("/api/team/organization/members/<string:target>/sign-in/reset")
    def cancel_server_organization_sign_in_reset(target):
        secured = secure()
        if not request.is_json or request.headers.get(team_header) != "1":
            abort(403)
        same_origin(secured)
        with tx() as con:
            actor = owner(con, secured)
        try:
            with closing(_connect(root)) as con:
                con.execute("BEGIN IMMEDIATE")
                identity, organization = anchor(con)
                row = _member(con, organization, target)
                if row["role"] == "owner":
                    con.rollback()
                    abort(409, "The organization owner has no reset link to cancel.")
                if row["state"] != "active":
                    con.rollback()
                    abort(409, "Only active members can have a reset link canceled.")
                invitation = con.execute(
                    """SELECT id FROM organization_invitation
                       WHERE organization=? AND member=? AND reset=1""",
                    (organization["id"], row["id"]),
                ).fetchone()
                if invitation is None:
                    con.rollback()
                    abort(409, "There is no pending reset link to cancel.")
                con.execute(
                    "DELETE FROM organization_invitation WHERE id=?",
                    (invitation["id"],),
                )
                _ensure_owner(con, organization, workspace)
                con.execute(
                    "UPDATE organization SET revision=? WHERE id=?",
                    (uuid4().hex, organization["id"]),
                )
                _audit(con, organization["id"], "team:" + actor["id"],
                       "sign_in_reset_canceled", identity["id"], "member")
                con.commit()
        except sqlite3.Error:
            abort(503, "Could not cancel this organization sign-in reset. Try again.")
        return private("", 204)

    @app.delete("/api/team/organization/members/<string:target>")
    def cancel_server_organization_invitation(target):
        secured = secure()
        if not request.is_json or request.headers.get(team_header) != "1":
            abort(403)
        same_origin(secured)
        with tx() as con:
            actor = owner(con, secured)
        try:
            with closing(_connect(root)) as con:
                con.execute("BEGIN IMMEDIATE")
                identity, organization = anchor(con)
                row = _member(con, organization, target)
                if row["role"] == "owner" or row["state"] != "invited":
                    con.rollback()
                    abort(409, "Only a pending member invitation can be canceled.")
                con.execute(
                    "DELETE FROM organization_invitation WHERE organization=? AND member=?",
                    (organization["id"], row["id"]),
                )
                con.execute(
                    "DELETE FROM organization_member WHERE organization=? AND id=?",
                    (organization["id"], row["id"]),
                )
                con.execute(
                    "UPDATE organization SET revision=? WHERE id=?",
                    (uuid4().hex, organization["id"]),
                )
                _audit(con, organization["id"], "team:" + actor["id"],
                       "invitation_canceled", identity["id"], "member")
                con.commit()
        except sqlite3.Error:
            abort(503, "Could not cancel this invitation. Try again.")
        return private("", 204)

    @app.post("/api/team/organization/members/<string:target>/remove")
    def remove_server_organization_member(target):
        secured = secure()
        body = json_mutation(secured, team_header)
        propagate = _propagate_value(body)
        with tx() as con:
            actor = owner(con, secured)
        actor_name = "team:" + actor["id"]
        organization_id = member_id = None
        targets = []
        intent_id = None
        try:
            with closing(_connect(root)) as con:
                con.execute("BEGIN IMMEDIATE")
                identity, organization = anchor(con)
                row = _member(con, organization, target)
                if row["role"] == "owner":
                    con.rollback()
                    abort(409, "The organization owner cannot be removed.")
                if row["state"] not in ("active", "suspended"):
                    con.rollback()
                    abort(409, "Only an active or suspended member can be removed.")
                organization_id = organization["id"]
                member_id = row["id"]
                if propagate:
                    targets = _member_link_targets(
                        con, organization_id, member_id,
                        revoked_causes=("member_suspended",),
                    )
                intent_id = _queue_propagation(
                    con, organization_id, member_id, "remove", actor_name,
                    targets if propagate else [],
                )
                con.execute(
                    """UPDATE organization_member
                       SET state='removed',removed=?,revision=?
                       WHERE organization=? AND id=?""",
                    (time.time(), uuid4().hex, organization["id"], row["id"]),
                )
                _revoke_member_authority(
                    con, organization["id"], row["id"], actor_name, cause="member_removed",
                )
                _ensure_owner(con, organization, workspace)
                con.execute(
                    "UPDATE organization SET revision=? WHERE id=?",
                    (uuid4().hex, organization["id"]),
                )
                _audit(con, organization["id"], actor_name,
                       "member_removed", identity["id"], "member")
                con.commit()
        except sqlite3.Error:
            abort(503, "Could not remove this member. Try again.")
        results = []
        if intent_id:
            try:
                results = _run_propagation(root, organization_id, intent_id)
            except sqlite3.Error:
                abort(503, "The member was removed, but its audit events could not be recorded. Retry to finish recording them.")
        payload = snapshot()
        if propagate:
            payload["propagation"] = results
        return private(jsonify(payload))

    @app.post("/api/team/organization/members/<string:target>/workspace-role")
    def change_server_workspace_role(target):
        secured = secure()
        body = json_mutation(secured, team_header)
        with tx() as con:
            actor = owner(con, secured)
        workspace_id, role = body.get("workspace"), body.get("role")
        try:
            with closing(_connect(root)) as con:
                identity, organization = anchor(con)
                row = _member(con, organization, target)
                if row["state"] != "active":
                    abort(409, "Only an active organization member can change a workspace role.")
                link = _workspace_role_target(con, organization, row, workspace_id)
                actor_name = "team:" + actor["id"]
                organization_id = organization["id"]
                member_id = row["id"]
                account_id = link["team_account"]
        except sqlite3.Error:
            abort(503, "Could not change this workspace role. Try again.")
        _change_organization_workspace_role(
            root, organization_id, actor_name, workspace_id, member_id, account_id, role,
        )
        return private(jsonify(snapshot()))

    return True
