"""Workspace privacy restrictions for team roles and their Library operations."""

import json
import logging
import secrets
import sqlite3
from urllib.parse import quote, unquote

from flask import abort, render_template, request

from browser_account_security import json_mutation, private, same_origin, secure_site
import library_privacy as sharing
from governance_errors import PolicyIntegrityError
import safe_json
from team_accounts import CONTRIBUTORS, active_member, current, note


logger = logging.getLogger(__name__)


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
RESTRICTED = dict(modes=["private"], domains=False, outbound=False, file_links=False)
_UNSPECIFIED = object()


def _context_resolved(work, folder):
    if work is not _UNSPECIFIED and work is not None and work != "":
        return True
    return folder is not _UNSPECIFIED and isinstance(folder, str) and bool(folder)


def search_prohibited(con):
    return bool(con.execute("SELECT 1 FROM team_public_search_policy WHERE singleton=1 AND prohibited=1").fetchone())


def account_editing_limited(con):
    return con.execute("SELECT 1 FROM team_account_edit_policy WHERE singleton=1 AND limited=1").fetchone() is not None


def public_search_allowed(con, origin):
    if not search_prohibited(con):
        return True
    secure = secure_site(origin, required=False)
    return secure is None or current(con, secure) is None


def _normalize_rule(value):
    if (not isinstance(value, dict) or value.keys() != {"modes", *FEATURES}
            or not isinstance(value["modes"], list) or any(
                not isinstance(mode, str) or mode not in MODES for mode in value["modes"]
            ) or "private" not in value["modes"] or any(type(value[key]) is not bool for key in FEATURES)):
        return None
    return value | {"modes": [mode for mode in MODES if mode in value["modes"]]}


def _hierarchy_violation(normalized):
    pairs = (
        ("contributor", "admin"),
        ("contributor_plus", "admin"),
        ("contributor", "contributor_plus"),
        ("viewer", "contributor"),
        ("viewer", "contributor_plus"),
        ("viewer", "admin"),
    )
    for lower, upper in pairs:
        if lower in normalized and upper in normalized:
            low, high = normalized[lower], normalized[upper]
            if (set(low["modes"]) - set(high["modes"])
                    or any(low[key] and not high[key] for key in FEATURES)):
                return True
    return False


def _valid_role_rules(rules, *, require_base=False):
    if (not isinstance(rules, dict) or not rules
            or any(role not in VALID_ROLES for role in rules)
            or (require_base and not {"admin", "contributor"} <= rules.keys())):
        return None
    normalized = {}
    for role, value in rules.items():
        rule = _normalize_rule(value)
        if rule is None:
            return None
        normalized[role] = rule
    if _hierarchy_violation(normalized):
        return None
    return normalized


def canonical_scope_key(key):
    if not isinstance(key, str):
        return None
    return key[7:] if key.startswith("folder:") else key


def _valid_scope_values(values):
    if not isinstance(values, dict) or not values or any(role not in VALID_ROLES for role in values):
        return None
    normalized = {}
    for role, value in values.items():
        rule = _normalize_rule(value)
        if rule is None:
            return None
        normalized[role] = rule
    if _hierarchy_violation(normalized):
        return None
    return normalized


def _valid_scopes(scopes):
    if not isinstance(scopes, dict):
        return None
    normalized = {}
    for key, values in scopes.items():
        canonical = canonical_scope_key(key)
        if (not isinstance(key, str) or not canonical or len(canonical) > 200
                or any(ord(char) < 32 for char in canonical) or canonical in normalized):
            return None
        selected = _valid_scope_values(values)
        if selected is None:
            return None
        normalized[canonical] = selected
    return normalized


def _policy_corrupt(reason):
    logger.error("Corrupt stored sharing policy: %s", reason)
    raise PolicyIntegrityError("The workspace sharing policy is unreadable.")


def _parse_document(raw):
    if not isinstance(raw, str):
        _policy_corrupt("policy document is not stored as text")
    try:
        parsed = json.loads(raw)
    except (TypeError, ValueError) as error:
        _policy_corrupt("invalid JSON: %s" % error)
    if not isinstance(parsed, dict):
        _policy_corrupt("policy document is not an object")
    if "rules" in parsed or "scopes" in parsed:
        rules = _valid_role_rules(parsed.get("rules"), require_base=True)
        if rules is None:
            _policy_corrupt("rules are invalid")
        scopes = _valid_scopes(parsed.get("scopes", {}))
        if scopes is None:
            _policy_corrupt("folder scopes are invalid")
        return rules, scopes
    rules = _valid_role_rules(parsed, require_base=True)
    if rules is None:
        _policy_corrupt("rules are invalid")
    return rules, {}


def _load_document(con):
    try:
        row = con.execute("SELECT revision,rules FROM team_sharing_policy WHERE singleton=1").fetchone()
    except sqlite3.Error as error:
        logger.error("Could not read the stored sharing policy: %s", error)
        raise PolicyIntegrityError("The workspace sharing policy is unreadable.") from error
    if not row:
        return "", DEFAULTS, {}
    rules, scopes = _parse_document(row["rules"])
    stored_scopes = {}
    try:
        scope_rows = con.execute(
            "SELECT scope,rules FROM team_sharing_policy_scope ORDER BY scope"
        ).fetchall()
    except sqlite3.Error as error:
        logger.error("Could not read stored sharing policy scopes: %s", error)
        raise PolicyIntegrityError("The workspace sharing policy is unreadable.") from error
    for scope in scope_rows:
        raw_key = scope["scope"]
        canonical = canonical_scope_key(raw_key)
        if not isinstance(raw_key, str) or not canonical:
            _policy_corrupt("scope key is empty")
        if canonical in stored_scopes:
            _policy_corrupt("duplicate folder scope alias for %s" % canonical)
        raw_value = scope["rules"]
        if not isinstance(raw_value, str):
            _policy_corrupt("scope rules are not stored as text for %s" % canonical)
        try:
            parsed = json.loads(raw_value)
        except (TypeError, ValueError) as error:
            _policy_corrupt("invalid scope JSON for %s: %s" % (canonical, error))
        selected = _valid_scope_values(parsed)
        if selected is None:
            _policy_corrupt("invalid scoped rules for %s" % canonical)
        stored_scopes[canonical] = selected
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
    except sqlite3.Error as error:
        logger.error("Could not read library folders for sharing policy options: %s", error)
        raise PolicyIntegrityError("The workspace sharing policy is unreadable.") from error
    return [dict(row) for row in rows]


def _validate_rule(value):
    normalized = _normalize_rule(value)
    if normalized is None:
        abort(400, "Keep Private available and use the listed sharing options.")
    return normalized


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
        viewer = normalized["viewer"]
        _hierarchy_error(viewer, contributor,
                         "A Viewer cannot have sharing options that a Contributor lacks.")
        if "contributor_plus" in normalized:
            _hierarchy_error(viewer, normalized["contributor_plus"],
                             "A Viewer cannot have sharing options that a Contributor Plus lacks.")
        _hierarchy_error(viewer, admin,
                         "A Viewer cannot have sharing options that an Administrator lacks.")
    return normalized


def validate_scopes(scopes):
    if not isinstance(scopes, dict):
        abort(400, "Choose folder sharing rules in a folder-to-role map.")
    normalized = {}
    for scope, values in scopes.items():
        canonical = canonical_scope_key(scope)
        if (not isinstance(scope, str) or not canonical or not 1 <= len(canonical) <= 200
                or any(ord(char) < 32 for char in canonical)):
            abort(400, "Choose an existing folder for each scoped sharing rule.")
        if canonical in normalized:
            abort(400, "Choose one folder key for each scoped sharing rule.")
        if not isinstance(values, dict) or not values or any(role not in VALID_ROLES for role in values):
            abort(400, "Choose sharing rules for valid team roles.")
        selected = {role: _validate_rule(value) for role, value in values.items()}
        for lower, upper, message in (
            ("contributor", "admin", "A Contributor cannot have sharing options that an Administrator lacks."),
            ("contributor_plus", "admin", "A Contributor Plus cannot have sharing options that an Administrator lacks."),
            ("contributor", "contributor_plus", "A Contributor cannot have sharing options that a Contributor Plus lacks."),
            ("viewer", "contributor", "A Viewer cannot have sharing options that a Contributor lacks."),
            ("viewer", "contributor_plus", "A Viewer cannot have sharing options that a Contributor Plus lacks."),
            ("viewer", "admin", "A Viewer cannot have sharing options that an Administrator lacks."),
        ):
            if lower in selected and upper in selected:
                _hierarchy_error(selected[lower], selected[upper], message)
        normalized[canonical] = selected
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
            rule = _cap_rule(scopes[key], role)
            if rule is not None:
                return rule
    return None


def canonical_folder_scope(key):
    """Decode an organization folder key such as ``path:/Team/Published``."""
    if not isinstance(key, str) or not key.startswith("path:/"):
        return None
    encoded = key[len("path:/"):]
    if not encoded:
        return None
    segments = []
    for segment in encoded.split("/"):
        if not segment or any(ord(char) < 32 for char in segment):
            return None
        try:
            value = unquote(segment, errors="strict")
        except UnicodeDecodeError:
            return None
        if not value or quote(value, safe="") != segment:
            return None
        segments.append(value)
    return segments


def folder_scope_key(con, folder_id):
    """Return a workspace-independent canonical path for one local folder."""
    if not folder_id:
        return None
    segments = []
    seen = set()
    current = folder_id
    while current:
        if current in seen:
            return None
        seen.add(current)
        row = con.execute("""SELECT f.name,f.parent FROM library_folder f
            WHERE f.id=? AND NOT EXISTS(
                SELECT 1 FROM library_deleted_item d WHERE d.kind='folder' AND d.item=f.id)""",
            (current,)).fetchone()
        if not row:
            return None
        segments.append(quote(row["name"], safe=""))
        current = row["parent"]
    return "path:/" + "/".join(reversed(segments)) if segments else None


def resolve_folder_scope(con, key):
    """Resolve a canonical organization folder path in this workspace."""
    segments = canonical_folder_scope(key)
    if segments is None:
        return None
    parent = None
    for name in segments:
        row = con.execute("""SELECT f.id FROM library_folder f
            WHERE f.parent IS ? AND f.name=? AND NOT EXISTS(
                SELECT 1 FROM library_deleted_item d WHERE d.kind='folder' AND d.item=f.id)""",
            (parent, name)).fetchone()
        if not row:
            return None
        parent = row["id"]
    return parent


def _scoped_rule_for(scopes, con, folder, role, *, canonical=False):
    if not scopes or not folder:
        return None
    seen = set()
    current = folder
    while current and current not in seen:
        seen.add(current)
        if canonical:
            key = folder_scope_key(con, current)
            rule = _scope_rule(scopes, key, role) if key else None
        else:
            rule = _scope_rule(scopes, current, role)
        if rule is not None:
            return rule
        try:
            row = con.execute("SELECT parent FROM library_folder WHERE id=?", (current,)).fetchone()
        except sqlite3.Error as error:
            logger.error("Could not resolve folder inheritance for sharing policy: %s", error)
            raise PolicyIntegrityError("The workspace sharing policy could not be applied.") from error
        current = row["parent"] if row else None
    return None


def _local_scopes_valid(con, scopes):
    if not scopes:
        return True
    if not isinstance(scopes, dict):
        return False
    seen = set()
    for key, selected in scopes.items():
        folder = canonical_scope_key(key)
        if not isinstance(folder, str) or not folder or not isinstance(selected, dict):
            return False
        if folder in seen or _valid_scope_values(selected) is None:
            return False
        seen.add(folder)
        if not con.execute("""SELECT 1 FROM library_folder f WHERE f.id=? AND NOT EXISTS(
            SELECT 1 FROM library_deleted_item d WHERE d.kind='folder' AND d.item=f.id)""",
            (folder,)).fetchone():
            return False
    return True


def _organization_scopes_valid(con, scopes):
    if not scopes:
        return True
    if not isinstance(scopes, dict):
        return False
    seen = set()
    for key, selected in scopes.items():
        if (not isinstance(key, str) or key in seen
                or canonical_folder_scope(key) is None
                or resolve_folder_scope(con, key) is None):
            return False
        if _valid_scope_values(selected) is None:
            return False
        seen.add(key)
    return True


def _scopes_apply_to_role(scopes, role):
    if not isinstance(scopes, dict):
        return True
    return any(_cap_rule(selected, role) is not None
               for selected in scopes.values() if isinstance(selected, dict))


def validate_organization_scopes(scopes, con=None):
    """Validate workspace-independent folder path scopes for an org policy."""
    normalized = validate_scopes(scopes)
    for key in normalized:
        if canonical_folder_scope(key) is None:
            abort(400, "Organization folder rules must use workspace-independent folder paths.")
        if con is not None and resolve_folder_scope(con, key) is None:
            abort(400, "Choose an existing folder path for each organization sharing rule.")
    return normalized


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
    except sqlite3.Error as error:
        logger.error("Could not resolve a work's folder for sharing policy: %s", error)
        raise PolicyIntegrityError("The workspace sharing policy could not be applied.") from error
    return row["folder"] if row else None


def _effective_local_modes(con, rules, scopes, folder, role):
    allowed = _base_rule(rules, role)
    scoped = _scoped_rule_for(scopes, con, folder, role)
    if scoped:
        allowed = _stricter(allowed, scoped)
    return set(allowed["modes"])


def _validate_scope_folders(con, scopes):
    for key in scopes:
        folder = key[7:] if key.startswith("folder:") else key
        if not folder or not con.execute("""SELECT 1 FROM library_folder f
            WHERE f.id=? AND NOT EXISTS(
                SELECT 1 FROM library_deleted_item d WHERE d.kind='folder' AND d.item=f.id)""",
                (folder,)).fetchone():
            abort(400, "Choose an existing folder for each scoped sharing rule.")


def _row_policy_role(con, row, work=None):
    try:
        stored = row["policy_role"]
    except (IndexError, KeyError):
        stored = None
    if stored in VALID_ROLES:
        return stored
    if stored in ("owner", "operator", "admin"):
        return "admin"
    if work:
        try:
            event = con.execute("""SELECT actor FROM team_membership_event
                WHERE action='video_privacy_requested' AND subject=?
                ORDER BY sequence DESC LIMIT 1""", (work,)).fetchone()
        except Exception:
            event = None
        if event:
            return sharing.policy_role_for_actor(con, event["actor"])
        try:
            owner = con.execute("""SELECT m.role FROM team_owned_work o
                JOIN team_member m ON m.id=o.member WHERE o.work=?""", (work,)).fetchone()
        except Exception:
            owner = None
        if owner:
            role = owner["role"]
            return "admin" if role in ("owner", "admin") else role if role in VALID_ROLES else "admin"
    return "admin"


def _settings_visibility(raw):
    try:
        return json.loads(raw).get("visibility")
    except (TypeError, ValueError, AttributeError):
        return None


def withdraw_policy_changes(con, old_rules, old_scopes, new_rules, new_scopes):
    cache = {}

    def removed(role, folder, visibility):
        if not visibility:
            return False
        role = role if role in VALID_ROLES else "admin"
        key = (role, folder)
        if key not in cache:
            previous = _effective_local_modes(con, old_rules, old_scopes, folder, role)
            candidate = _effective_local_modes(con, new_rules, new_scopes, folder, role)
            cache[key] = previous - candidate
        return visibility in cache[key]

    withdrawn = 0
    for row in con.execute("SELECT * FROM library_privacy_change").fetchall():
        uid = row["work"]
        role = _row_policy_role(con, row, uid)
        folder = _folder_for(con, work=uid)
        _, visibility = _privacy_mode(row["settings"])
        if not sharing.protected_route(con, uid) and removed(role, folder, visibility):
            sharing.cancel_pending(con, row)
    for row in con.execute("SELECT * FROM library_privacy").fetchall():
        uid = row["work"]
        role = _row_policy_role(con, row, uid)
        folder = _folder_for(con, work=uid)
        _, visibility = _privacy_mode(row["settings"])
        if not sharing.protected_route(con, uid) and removed(role, folder, visibility):
            sharing.save(con, uid, json.dumps(sharing.DEFAULTS), None,
                         secrets.token_hex(16), None, policy_role=role)
            withdrawn += 1
    for row in con.execute("SELECT * FROM library_folder_privacy").fetchall():
        role = _row_policy_role(con, row)
        settings, visibility = _privacy_mode(row["settings"])
        if row["folder"] and removed(role, row["folder"], visibility):
            settings.update(sharing.DEFAULTS)
            con.execute("UPDATE library_folder_privacy SET settings=?,password_hash=NULL WHERE folder=?",
                        (json.dumps(settings), row["folder"]))
    for row in con.execute("SELECT actor,settings FROM library_upload_defaults").fetchall():
        role = sharing.policy_role_for_actor(con, row["actor"])
        settings, visibility = _privacy_mode(row["settings"])
        if removed(role, None, visibility):
            settings.update(sharing.DEFAULTS)
            con.execute("UPDATE library_upload_defaults SET settings=?,password_hash=NULL WHERE actor=?",
                        (json.dumps(settings), row["actor"]))
    workspace_removed = (
        _effective_local_modes(con, old_rules, old_scopes, None, "admin")
        - _effective_local_modes(con, new_rules, new_scopes, None, "admin")
    )
    if workspace_removed:
        import unified_presets
        unified_presets.reconcile_withdrawn_upload_modes(con, workspace_removed)
    return withdrawn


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
    if cap is None:
        return allowed
    normalized_allowed = _normalize_rule(allowed)
    normalized_cap = _normalize_rule(cap)
    if normalized_allowed is None or normalized_cap is None:
        logger.error("Failing closed because a sharing rule or organization cap is malformed.")
        return dict(RESTRICTED, modes=list(RESTRICTED["modes"]))
    return {
        "modes": [mode for mode in MODES if mode in normalized_allowed["modes"]
                  and mode in normalized_cap["modes"]],
        "domains": normalized_allowed["domains"] and normalized_cap["domains"],
        "outbound": normalized_allowed["outbound"] and normalized_cap["outbound"],
        "file_links": normalized_allowed["file_links"] and normalized_cap["file_links"],
    }


def register(app, tx, origin, team_member, operator_name, organization_policy=None):
    def policy_provider():
        value = organization_policy() if callable(organization_policy) else organization_policy
        return value

    def access(con, member=None, *, work=_UNSPECIFIED, folder=_UNSPECIFIED):
        member = member if member is not None else team_member(con)
        if member and not active_member(con, member["id"], columns="m.id"):
            return dict(RESTRICTED, modes=list(RESTRICTED["modes"]))
        if member and member["role"] != "owner":
            try:
                _, rules, scopes = _load_document(con)
                role = member["role"]
                allowed = _base_rule(rules, role)
                allowed = dict(allowed, modes=list(allowed["modes"]))
                context_supplied = _context_resolved(work, folder)
                work_value = None if work is _UNSPECIFIED else work
                folder_value = None if folder is _UNSPECIFIED else folder
                folder_id = _folder_for(con, work=work_value, folder=folder_value)
                if not _local_scopes_valid(con, scopes):
                    return dict(RESTRICTED, modes=list(RESTRICTED["modes"]))
                if not context_supplied and _scopes_apply_to_role(scopes, role):
                    return dict(RESTRICTED, modes=list(RESTRICTED["modes"]))
                scoped = _scoped_rule_for(scopes, con, folder_id, role)
                if scoped:
                    allowed = _stricter(allowed, scoped)
                provider = policy_provider()
                if provider is not None:
                    try:
                        current = provider.current()
                    except Exception as error:
                        logger.error("Could not read the organization sharing policy: %s", error)
                        return dict(RESTRICTED, modes=list(RESTRICTED["modes"]))
                    if current is not None and not isinstance(current, dict):
                        _policy_corrupt("organization policy provider returned an invalid document")
                    if current and current.get("decision") == "accepted":
                        org_scopes = current.get("scopes") or {}
                        if not _organization_scopes_valid(con, org_scopes):
                            return dict(RESTRICTED, modes=list(RESTRICTED["modes"]))
                        if not context_supplied and _scopes_apply_to_role(org_scopes, role):
                            return dict(RESTRICTED, modes=list(RESTRICTED["modes"]))
                        cap = _cap_rule(current.get("rules") or {}, role)
                        if cap:
                            allowed = _stricter(allowed, cap)
                        org_scoped = _scoped_rule_for(
                            org_scopes, con, folder_id, role, canonical=True)
                        if org_scoped:
                            allowed = _stricter(allowed, org_scoped)
                return allowed
            except (PolicyIntegrityError, sqlite3.Error) as error:
                logger.error("Failing closed because the sharing policy is unreadable: %s", error)
                return dict(RESTRICTED, modes=list(RESTRICTED["modes"]))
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

    def enforce(con, *, settings=None, prior=None, feature=None, work=_UNSPECIFIED, folder=_UNSPECIFIED):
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
        try:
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
                    withdrawn = withdraw_policy_changes(con, rules, scopes, candidate, candidate_scopes)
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
        except (PolicyIntegrityError, sqlite3.Error):
            abort(503, "The workspace sharing policy is unreadable. Restore valid policy data before continuing.")

    @app.get("/api/team/organization-policy")
    def organization_sharing_policy():
        secure = secure_site(origin)
        same_origin(secure)
        try:
            with tx() as con:
                policy_actor(con)
                provider = policy_provider()
                current = provider.current() if provider is not None else None
        except (PolicyIntegrityError, sqlite3.Error):
            abort(503, "The organization sharing policy is unreadable. Try again after repairing organization data.")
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
        try:
            with tx() as con:
                actor = policy_actor(con)
                provider = policy_provider()
                if provider is None:
                    abort(404, "This workspace is not connected to an organization policy.")
                current = provider.decide(revision, accepted, actor)
        except (PolicyIntegrityError, sqlite3.Error):
            abort(503, "The organization sharing policy is unreadable. Try again after repairing organization data.")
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
