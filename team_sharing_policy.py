"""Workspace privacy restrictions for team roles and their Library operations."""

import json
import secrets

from flask import abort, render_template, request

from browser_account_security import json_mutation, private, same_origin, secure_site
import library_privacy as sharing
from team_accounts import CONTRIBUTORS, current, note


SCHEMA = """
CREATE TABLE IF NOT EXISTS team_public_search_policy(
 singleton INTEGER PRIMARY KEY CHECK(singleton=1), prohibited INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS team_account_edit_policy(
 singleton INTEGER PRIMARY KEY CHECK(singleton=1), limited INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS team_sharing_policy(
 singleton INTEGER PRIMARY KEY CHECK(singleton=1), revision TEXT NOT NULL, rules TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS team_sharing_policy_scope(
 scope TEXT PRIMARY KEY, rules TEXT NOT NULL);
"""
ROLE_NAMES = {"admin": "Administrators", "contributor": "Contributors and Contributors Plus"}
EXTENDED_ROLES = {"contributor_plus": "Contributors Plus", "viewer": "Viewers"}
VALID_ROLES = ("admin", "contributor", "contributor_plus", "viewer")
MODES = {
    "private": "Private", "password": "Password", "unlisted": "Unlisted",
    "public": "Public", "embed_only": "Embed only",
}
FEATURES = {
    "domains": "Update embed settings",
    "outbound": "Publish to third-party destinations",
    "file_links": "Manage direct video file links",
}
UNRESTRICTED = dict(modes=list(MODES), **dict.fromkeys(FEATURES, True))
DEFAULTS = {
    "admin": UNRESTRICTED,
    "contributor": dict(modes=["private"], **dict.fromkeys(FEATURES, False)),
}


def search_prohibited(con):
    return bool(con.execute("SELECT 1 FROM team_public_search_policy WHERE singleton=1 AND prohibited=1").fetchone())


def account_editing_limited(con):
    return con.execute("SELECT 1 FROM team_account_edit_policy WHERE singleton=1 AND limited=1").fetchone() is not None


def public_search_allowed(con, origin):
    if not search_prohibited(con):
        return True
    secure = secure_site(origin, required=False)
    return secure is None or current(con, secure) is None


def _parse_document(raw):
    try:
        parsed = json.loads(raw)
    except (TypeError, ValueError):
        return DEFAULTS, {}
    if isinstance(parsed, dict) and ("rules" in parsed or "scopes" in parsed):
        rules = parsed.get("rules")
        scopes = parsed.get("scopes")
        return (rules if isinstance(rules, dict) else DEFAULTS,
                scopes if isinstance(scopes, dict) else {})
    return (parsed if isinstance(parsed, dict) else DEFAULTS), {}


def _load_document(con):
    row = con.execute("SELECT revision,rules FROM team_sharing_policy WHERE singleton=1").fetchone()
    if not row:
        return "", DEFAULTS, {}
    rules, scopes = _parse_document(row["rules"])
    stored_scopes = {}
    try:
        for scope in con.execute("SELECT scope,rules FROM team_sharing_policy_scope ORDER BY scope"):
            try:
                stored_scopes[scope["scope"]] = json.loads(scope["rules"])
            except (TypeError, ValueError):
                continue
    except Exception:
        stored_scopes = {}
    if stored_scopes:
        scopes = stored_scopes
    return row["revision"], rules, scopes


def load(con):
    revision, rules, _ = _load_document(con)
    return revision, rules


def load_scopes(con):
    return _load_document(con)[2]


def _folder_options(con):
    try:
        rows = con.execute("""WITH RECURSIVE paths(id,title) AS (
            SELECT id,name FROM library_folder WHERE parent IS NULL AND NOT EXISTS (
                SELECT 1 FROM library_deleted_item d WHERE d.kind='folder' AND d.item=library_folder.id)
            UNION ALL
            SELECT f.id,paths.title || ' / ' || f.name FROM library_folder f JOIN paths ON f.parent=paths.id
            WHERE NOT EXISTS (SELECT 1 FROM library_deleted_item d WHERE d.kind='folder' AND d.item=f.id)
        ) SELECT id,title FROM paths ORDER BY title COLLATE NOCASE,id""").fetchall()
    except Exception:
        return []
    return [dict(row) for row in rows]


def _validate_rule(value):
    if (not isinstance(value, dict) or value.keys() != {"modes", *FEATURES}
            or not isinstance(value["modes"], list) or any(
                not isinstance(mode, str) or mode not in MODES for mode in value["modes"]
            ) or "private" not in value["modes"] or any(type(value[key]) is not bool for key in FEATURES)):
        abort(400, "Keep Private available and use the listed sharing options.")
    return value | {"modes": [mode for mode in MODES if mode in value["modes"]]}


def _hierarchy_error(lower, upper, label):
    if set(lower["modes"]) - set(upper["modes"]) or any(lower[key] and not upper[key] for key in FEATURES):
        abort(400, label)


def validate(rules, *, scoped=False):
    if not isinstance(rules, dict) or not {"admin", "contributor"} <= rules.keys() or any(
        key not in VALID_ROLES for key in rules
    ):
        abort(400, "Choose sharing rules for both team roles.")
    normalized = {role: _validate_rule(value) for role, value in rules.items()}
    admin, contributor = normalized["admin"], normalized["contributor"]
    _hierarchy_error(contributor, admin, "A Contributor cannot have sharing options that an Administrator lacks.")
    if "contributor_plus" in normalized:
        plus = normalized["contributor_plus"]
        _hierarchy_error(plus, admin, "A Contributor Plus cannot have sharing options that an Administrator lacks.")
        _hierarchy_error(contributor, plus, "A Contributor cannot have sharing options that a Contributor Plus lacks.")
    if "viewer" in normalized:
        _hierarchy_error(normalized["viewer"], contributor,
                         "A Viewer cannot have sharing options that a Contributor lacks.")
    return normalized


def validate_scopes(scopes):
    if not isinstance(scopes, dict):
        abort(400, "Choose folder sharing rules in a folder-to-role map.")
    normalized = {}
    for scope, values in scopes.items():
        if (not isinstance(scope, str) or not 1 <= len(scope) <= 200
                or any(ord(char) < 32 for char in scope)):
            abort(400, "Choose an existing folder for each scoped sharing rule.")
        if not isinstance(values, dict) or not values or any(role not in VALID_ROLES for role in values):
            abort(400, "Choose sharing rules for valid team roles.")
        selected = {role: _validate_rule(value) for role, value in values.items()}
        if "admin" in selected and "contributor" in selected:
            _hierarchy_error(selected["contributor"], selected["admin"],
                             "A Contributor cannot have sharing options that an Administrator lacks.")
        if "contributor_plus" in selected:
            if "admin" in selected:
                _hierarchy_error(selected["contributor_plus"], selected["admin"],
                                 "A Contributor Plus cannot have sharing options that an Administrator lacks.")
            if "contributor" in selected:
                _hierarchy_error(selected["contributor"], selected["contributor_plus"],
                                 "A Contributor cannot have sharing options that a Contributor Plus lacks.")
        if "viewer" in selected and "contributor" in selected:
            _hierarchy_error(selected["viewer"], selected["contributor"],
                             "A Viewer cannot have sharing options that a Contributor lacks.")
        normalized[scope] = selected
    return normalized


def _base_rule(rules, role):
    if role == "admin":
        return rules.get("admin", UNRESTRICTED)
    if role == "contributor_plus":
        if "contributor_plus" in rules:
            return rules["contributor_plus"]
        return rules.get("contributor", DEFAULTS["contributor"])
    if role == "contributor":
        return rules.get("contributor", DEFAULTS["contributor"])
    if role == "viewer":
        return rules.get("viewer", DEFAULTS["contributor"])
    return DEFAULTS["contributor"]


def _cap_rule(rules, role):
    if role == "admin":
        return rules.get("admin")
    if role == "contributor_plus":
        return rules.get("contributor_plus") or rules.get("contributor")
    if role == "contributor":
        return rules.get("contributor")
    if role == "viewer":
        return rules.get("viewer") or rules.get("contributor")
    return None


def _scope_rule(scopes, folder, role):
    for key in (folder, "folder:" + folder):
        if key in scopes and isinstance(scopes[key], dict):
            selected = scopes[key]
            if role == "admin":
                return selected.get("admin")
            if role == "contributor_plus":
                return selected.get("contributor_plus") or selected.get("contributor")
            if role == "contributor":
                return selected.get("contributor")
            if role == "viewer":
                return selected.get("viewer") or selected.get("contributor")
    return None


def _scoped_rule_for(scopes, con, folder, role):
    if not scopes or not folder:
        return None
    seen = set()
    current = folder
    while current and current not in seen:
        seen.add(current)
        for key in (current, "folder:" + current):
            rule = _scope_rule(scopes, key, role)
            if rule is not None:
                return rule
        try:
            row = con.execute("SELECT parent FROM library_folder WHERE id=?", (current,)).fetchone()
        except Exception:
            row = None
        current = row["parent"] if row else None
    return None


def _folder_for(con, work=None, folder=None):
    if folder is not None:
        return folder
    if work is None:
        return None
    if isinstance(work, dict):
        work = work.get("id") or work.get("work")
    if not work:
        return None
    try:
        row = con.execute("SELECT folder FROM library_placement WHERE work=?", (str(work),)).fetchone()
    except Exception:
        return None
    return row["folder"] if row else None


def _folder_branch(con, folder):
    try:
        return {row[0] for row in con.execute("""WITH RECURSIVE branch(id) AS (
            SELECT ? UNION SELECT f.id FROM library_folder f JOIN branch b ON f.parent=b.id
            WHERE NOT EXISTS(SELECT 1 FROM library_deleted_item d WHERE d.kind='folder' AND d.item=f.id)
        ) SELECT id FROM branch""", (folder,))}
    except Exception:
        return {folder}


def _effective_local_modes(con, rules, scopes, folder, role):
    allowed = _base_rule(rules, role)
    scoped = _scoped_rule_for(scopes, con, folder, role)
    if scoped:
        allowed = _stricter(allowed, scoped)
    return set(allowed["modes"])


def _scoped_removed_modes(con, old_rules, old_scopes, new_rules, new_scopes):
    result = {}
    folders = {key[7:] if key.startswith("folder:") else key
               for key in set(old_scopes) | set(new_scopes)}
    for folder in sorted(folders):
        removed = set()
        for role in VALID_ROLES:
            previous = _effective_local_modes(con, old_rules, old_scopes, folder, role)
            candidate = _effective_local_modes(con, new_rules, new_scopes, folder, role)
            removed |= previous - candidate
        if removed:
            result[folder] = removed
    return result


def _validate_scope_folders(con, scopes):
    for key in scopes:
        folder = key[7:] if key.startswith("folder:") else key
        if not folder or not con.execute("""SELECT 1 FROM library_folder f
            WHERE f.id=? AND NOT EXISTS(
                SELECT 1 FROM library_deleted_item d WHERE d.kind='folder' AND d.item=f.id)""",
                (folder,)).fetchone():
            abort(400, "Choose an existing folder for each scoped sharing rule.")


def withdraw_removed_modes(con, removed, *, folder=None):
    if not removed:
        return 0
    folders = _folder_branch(con, folder) if folder is not None else None
    works = None
    if folders is not None:
        works = {row[0] for row in con.execute("SELECT work,folder FROM library_placement")
                 if row[1] in folders}

    def in_scope(work):
        return works is None or work in works

    withdrawn = 0
    for row in con.execute("SELECT * FROM library_privacy_change").fetchall():
        if (in_scope(row["work"]) and json.loads(row["settings"])["visibility"] in removed
                and not sharing.protected_route(con, row["work"])):
            sharing.cancel_pending(con, row)
    for row in con.execute("SELECT work,settings FROM library_privacy").fetchall():
        if (in_scope(row["work"]) and json.loads(row["settings"])["visibility"] in removed
                and not sharing.protected_route(con, row["work"])):
            sharing.save(con, row["work"], json.dumps(sharing.DEFAULTS), None, secrets.token_hex(16), None)
            withdrawn += 1
    tables = ("library_upload_defaults", "library_folder_privacy") if folder is None else ("library_folder_privacy",)
    for table in tables:
        if table == "library_folder_privacy" and folders is not None:
            con.executemany(f"""UPDATE {table} SET settings=json_patch(settings,?),password_hash=NULL
                WHERE folder=? AND json_extract(settings,'$.visibility')=?""",
                [(json.dumps(sharing.DEFAULTS), folder_id, mode)
                 for folder_id in folders for mode in removed])
            continue
        con.executemany(f"""UPDATE {table} SET settings=json_patch(settings,?),password_hash=NULL
            WHERE json_extract(settings,'$.visibility')=?""", [(json.dumps(sharing.DEFAULTS), mode) for mode in removed])
    return withdrawn


def _stricter(allowed, cap):
    """Return the intersection of local sharing rules and an organization cap."""
    if not isinstance(cap, dict):
        return allowed
    modes = cap.get("modes")
    if not isinstance(modes, list):
        return allowed
    return {
        "modes": [mode for mode in MODES if mode in allowed["modes"] and mode in modes],
        "domains": allowed["domains"] and cap.get("domains") is True,
        "outbound": allowed["outbound"] and cap.get("outbound") is True,
        "file_links": allowed["file_links"] and cap.get("file_links") is True,
    }


def register(app, tx, origin, team_member, operator_name, organization_policy=None):
    def policy_provider():
        value = organization_policy() if callable(organization_policy) else organization_policy
        return value

    def access(con, member=None, *, work=None, folder=None):
        member = member if member is not None else team_member(con)
        if member and member["role"] != "owner":
            _, rules, scopes = _load_document(con)
            role = member["role"]
            allowed = _base_rule(rules, role)
            allowed = dict(allowed, modes=list(allowed["modes"]))
            folder_id = _folder_for(con, work=work, folder=folder)
            scoped = _scoped_rule_for(scopes, con, folder_id, role)
            if scoped:
                allowed = _stricter(allowed, scoped)
            provider = policy_provider()
            if provider is not None:
                current = provider.current()
                if current and current.get("decision") == "accepted":
                    cap = _cap_rule(current.get("rules") or {}, role)
                    if cap:
                        allowed = _stricter(allowed, cap)
                    org_scoped = _scoped_rule_for(
                        current.get("scopes") or {}, con, folder_id, role)
                    if org_scoped:
                        allowed = _stricter(allowed, org_scoped)
            return allowed
        return dict(UNRESTRICTED, modes=list(UNRESTRICTED["modes"]))

    def policy_actor(con):
        member = team_member(con)
        if member:
            if member["role"] != "owner":
                abort(403, "Only the workspace Owner can decide the organization sharing policy.")
            return "member:" + member["id"]
        actor = operator_name(con)
        if actor:
            return actor
        abort(403, "Only the workspace Owner can decide the organization sharing policy.")

    def enforce(con, *, settings=None, prior=None, feature=None, work=None, folder=None):
        allowed = access(con, work=work, folder=folder)
        if feature and not allowed[feature]:
            abort(403, "This setting is restricted by the workspace sharing policy.")
        if settings is None:
            return
        if settings["visibility"] not in allowed["modes"]:
            abort(403, "This visibility is restricted by the workspace sharing policy.")
        if settings["visibility"] == "private" or allowed["domains"]:
            return
        previous = prior if prior is not None else sharing.DEFAULTS
        if (settings["embed"], settings["domains"]) != (previous["embed"], previous["domains"]):
            abort(403, "Changing embed settings is restricted by the workspace sharing policy.")

    @app.get("/team/sharing-policy")
    def team_sharing_policy_page():
        secure_site(origin)
        return private(render_template("team_sharing_policy.html", roles=ROLE_NAMES | EXTENDED_ROLES,
                                       modes=MODES, features=FEATURES))

    @app.route("/api/team/sharing-policy", methods=("GET", "PUT"))
    def team_sharing_policy():
        secure = secure_site(origin)
        same_origin(secure)
        body = json_mutation(secure, "X-CuePorch-Team") if request.method == "PUT" else None
        with tx() as con:
            actor = operator_name(con)
            member = team_member(con)
            if not actor or (member and member["role"] != "owner"):
                abort(403, "Opening the sharing policy requires the Owner or installation credential.")
            revision, rules, scopes = _load_document(con)
            withdrawn = 0
            if body is not None:
                if body.get("revision") != revision:
                    abort(409, "Sharing restrictions changed. Reload before saving.")
                if "prohibit_public_search" in body:
                    prohibited = body["prohibit_public_search"]
                    if type(prohibited) is not bool:
                        abort(400, "Choose whether to prohibit team public search.")
                    con.execute("INSERT OR REPLACE INTO team_public_search_policy VALUES(1,?)", (prohibited,))
                if "limit_account_editing" in body:
                    limited = body["limit_account_editing"]
                    if type(limited) is not bool:
                        abort(400, "Choose whether to limit team account editing.")
                    if limited != account_editing_limited(con):
                        con.execute("INSERT OR REPLACE INTO team_account_edit_policy VALUES(1,?)", (limited,))
                        con.execute("DELETE FROM account_email_verification WHERE scope='team-address-change'")
                        note(con, actor, "team_account_editing_limited" if limited else "team_account_editing_allowed",
                             "workspace")
                candidate = validate(body.get("rules"))
                if "scopes" in body:
                    candidate_scopes = validate_scopes(body["scopes"])
                    _validate_scope_folders(con, candidate_scopes)
                else:
                    candidate_scopes = scopes
                removed = set(_base_rule(rules, "admin")["modes"]) - set(candidate["admin"]["modes"])
                withdrawn = withdraw_removed_modes(con, removed)
                for folder, modes in _scoped_removed_modes(
                        con, rules, scopes, candidate, candidate_scopes).items():
                    withdrawn += withdraw_removed_modes(con, modes, folder=folder)
                rules, revision = candidate, secrets.token_hex(16)
                con.execute("""INSERT INTO team_sharing_policy VALUES(1,?,?) ON CONFLICT(singleton)
                    DO UPDATE SET revision=excluded.revision,rules=excluded.rules""", (revision, json.dumps(rules)))
                con.execute("DELETE FROM team_sharing_policy_scope")
                con.executemany("INSERT INTO team_sharing_policy_scope VALUES(?,?)",
                                [(scope, json.dumps(value)) for scope, value in candidate_scopes.items()])
                scopes = candidate_scopes
                note(con, actor, "sharing_policy_changed", "workspace", f"{withdrawn} videos moved to Private")
            payload = dict(revision=revision, rules=rules, withdrawn=withdrawn,
                           prohibit_public_search=search_prohibited(con),
                           limit_account_editing=account_editing_limited(con))
            if scopes:
                payload["scopes"] = scopes
            if request.method == "GET":
                payload["folders"] = _folder_options(con)
            return private(payload)

    @app.get("/api/team/organization-policy")
    def organization_sharing_policy():
        secure = secure_site(origin)
        same_origin(secure)
        with tx() as con:
            policy_actor(con)
            provider = policy_provider()
            current = provider.current() if provider is not None else None
        if current is None:
            return private(dict(available=False))
        return private(dict(available=True, **current))

    def decide_organization_sharing_policy(accepted):
        secure = secure_site(origin)
        same_origin(secure)
        body = json_mutation(secure, "X-CuePorch-Team")
        revision = body.get("revision") if isinstance(body, dict) else None
        if not isinstance(revision, str):
            abort(400, "Reload the organization sharing policy before deciding.")
        with tx() as con:
            actor = policy_actor(con)
            provider = policy_provider()
            if provider is None:
                abort(404, "This workspace is not connected to an organization policy.")
            current = provider.decide(revision, accepted, actor)
        if current is None:
            abort(409, "The organization sharing policy is no longer available.")
        return private(dict(available=True, **current))

    @app.post("/api/team/organization-policy/accept")
    def accept_organization_sharing_policy():
        return decide_organization_sharing_policy(True)

    @app.post("/api/team/organization-policy/decline")
    def decline_organization_sharing_policy():
        return decide_organization_sharing_policy(False)

    return access, enforce
