"""Workspace privacy restrictions for team roles and their Library operations."""

import json
import secrets

from flask import abort, render_template, request

from browser_account_security import json_mutation, private, same_origin, secure_site
import library_privacy as sharing
import safe_json
from team_accounts import CONTRIBUTORS, current, note


SCHEMA = """
CREATE TABLE IF NOT EXISTS team_public_search_policy(
 singleton INTEGER PRIMARY KEY CHECK(singleton=1), prohibited INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS team_account_edit_policy(
 singleton INTEGER PRIMARY KEY CHECK(singleton=1), limited INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS team_sharing_policy(
 singleton INTEGER PRIMARY KEY CHECK(singleton=1), revision TEXT NOT NULL, rules TEXT NOT NULL);
"""
ROLE_NAMES = {"admin": "Administrators", "contributor": "Contributors and Contributors Plus"}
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


def load(con):
    row = con.execute("SELECT revision,rules FROM team_sharing_policy WHERE singleton=1").fetchone()
    if not row:
        return "", DEFAULTS
    rules = safe_json.loads(row["rules"])
    return (row["revision"], rules) if isinstance(rules, dict) else ("", DEFAULTS)


def validate(rules):
    if not isinstance(rules, dict) or rules.keys() != ROLE_NAMES.keys():
        abort(400, "Choose sharing rules for both team roles.")
    for value in rules.values():
        if (not isinstance(value, dict) or value.keys() != {"modes", *FEATURES}
                or not isinstance(value["modes"], list) or any(
                    not isinstance(mode, str) or mode not in MODES for mode in value["modes"]
                ) or "private" not in value["modes"] or any(type(value[key]) is not bool for key in FEATURES)):
            abort(400, "Keep Private available and use the listed sharing options.")
    admin, contributor = rules["admin"], rules["contributor"]
    if set(contributor["modes"]) - set(admin["modes"]) or any(contributor[key] and not admin[key] for key in FEATURES):
        abort(400, "A Contributor cannot have sharing options that an Administrator lacks.")
    return {role: value | {"modes": [mode for mode in MODES if mode in value["modes"]]} for role, value in rules.items()}


def _privacy_mode(raw):
    settings = safe_json.loads(raw)
    if not isinstance(settings, dict):
        return None, None
    visibility = settings.get("visibility")
    if not isinstance(visibility, str) or visibility not in sharing.MODES:
        return None, None
    return settings, visibility


def withdraw_removed_modes(con, removed):
    if not removed:
        return 0
    withdrawn = 0
    for row in con.execute("SELECT * FROM library_privacy_change").fetchall():
        _, visibility = _privacy_mode(row["settings"])
        if visibility in removed and not sharing.protected_route(con, row["work"]):
            sharing.cancel_pending(con, row)
    for row in con.execute("SELECT work,settings FROM library_privacy").fetchall():
        _, visibility = _privacy_mode(row["settings"])
        if visibility in removed and not sharing.protected_route(con, row["work"]):
            sharing.save(con, row["work"], json.dumps(sharing.DEFAULTS), None, secrets.token_hex(16), None)
            withdrawn += 1
    for table, key in (("library_upload_defaults", "actor"), ("library_folder_privacy", "folder")):
        rows = con.execute(f"SELECT {key},settings FROM {table}").fetchall()
        for key_value, raw in rows:
            settings, visibility = _privacy_mode(raw)
            if visibility in removed:
                settings.update(sharing.DEFAULTS)
                con.execute(f"UPDATE {table} SET settings=?,password_hash=NULL WHERE {key}=?",
                            (json.dumps(settings), key_value))
    import unified_presets
    unified_presets.reconcile_withdrawn_upload_modes(con, removed)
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

    def access(con, member=None):
        member = member if member is not None else team_member(con)
        if member and member["role"] != "owner":
            _, rules = load(con)
            role = "contributor" if member["role"] in CONTRIBUTORS else member["role"]
            allowed = rules.get(role, DEFAULTS["contributor"])
            provider = policy_provider()
            if provider is not None and role == "contributor":
                current = provider.current()
                if current and current.get("decision") == "accepted":
                    allowed = _stricter(
                        allowed,
                        (current.get("rules") or {}).get("contributor"),
                    )
            return allowed
        return UNRESTRICTED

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

    def enforce(con, *, settings=None, prior=None, feature=None):
        allowed = access(con)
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
        return private(render_template("team_sharing_policy.html", roles=ROLE_NAMES, modes=MODES, features=FEATURES))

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
            revision, rules = load(con)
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
                removed = set(rules["admin"]["modes"]) - set(candidate["admin"]["modes"])
                withdrawn = withdraw_removed_modes(con, removed)
                rules, revision = candidate, secrets.token_hex(16)
                con.execute("""INSERT INTO team_sharing_policy VALUES(1,?,?) ON CONFLICT(singleton)
                    DO UPDATE SET revision=excluded.revision,rules=excluded.rules""", (revision, json.dumps(rules)))
                note(con, actor, "sharing_policy_changed", "workspace", f"{withdrawn} videos moved to Private")
            return private(dict(revision=revision, rules=rules, withdrawn=withdrawn,
                                prohibit_public_search=search_prohibited(con),
                                limit_account_editing=account_editing_limited(con)))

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
