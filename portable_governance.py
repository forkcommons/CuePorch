"""Export and restore workspace governance configuration without local credentials."""

from contextlib import closing
import json
import math
from pathlib import Path
import secrets
import sqlite3

from cueporch import checksum
from live_slide_recovery import has_table
import library_privacy
import safe_json
import team_ai_policy
import team_group_roles
import team_sharing_policy


COUNT_KEYS = (
    "team_member_suspension",
    "team_public_search_policy",
    "team_account_edit_policy",
    "team_sharing_policy",
    "team_sharing_policy_scope",
    "team_ai_policy",
    "team_group_role",
    "team_member_role_override",
    "library_privacy",
    "library_privacy_change",
    "library_folder_privacy",
)
VALID_POLICY_ROLES = frozenset(team_sharing_policy.VALID_ROLES)


def _json(text, label):
    if not isinstance(text, str):
        raise ValueError(label + " is not stored as JSON text.")

    def pairs(values):
        result = {}
        for key, value in values:
            if key in result:
                raise ValueError(label + " contains a duplicate JSON key.")
            result[key] = value
        return result

    def constant(_value):
        raise ValueError(label + " contains an invalid JSON constant.")

    try:
        parsed = json.loads(text, object_pairs_hook=pairs, parse_constant=constant)
    except (TypeError, ValueError, RecursionError) as error:
        raise ValueError(label + " contains invalid JSON.") from error
    if not safe_json.within_depth(parsed):
        raise ValueError(label + " is nested too deeply.")
    return parsed


def _object(value, label):
    if not isinstance(value, dict):
        raise ValueError(label + " is not a JSON object.")
    return value


def _columns(db, table):
    return {row[1] for row in db.execute("PRAGMA table_info(" + table + ")")}


def _text_field(value, label):
    if not isinstance(value, str) or not value:
        raise ValueError(label + " is missing or invalid.")
    return value


def _time_field(value, label):
    if type(value) not in (int, float) or not math.isfinite(value):
        raise ValueError(label + " is missing or invalid.")
    return value


def _optional_role(value, label):
    if value is None:
        return None
    if not isinstance(value, str) or value not in VALID_POLICY_ROLES:
        raise ValueError(label + " names an unknown policy role.")
    return value


def _privacy_settings(value, label):
    settings = _object(value, label)
    if set(settings) != set(library_privacy.DEFAULTS):
        raise ValueError(label + " has unknown or missing settings.")
    if settings["visibility"] not in library_privacy.MODES:
        raise ValueError(label + " has an invalid visibility.")
    if settings["embed"] not in ("disabled", "anywhere", "domains"):
        raise ValueError(label + " has an invalid embed setting.")
    if type(settings["download"]) is not bool:
        raise ValueError(label + " has an invalid download setting.")
    domains = settings["domains"]
    if not isinstance(domains, list) or len(domains) > 50:
        raise ValueError(label + " has invalid embed domains.")
    normalized = []
    for domain in domains:
        if not isinstance(domain, str):
            raise ValueError(label + " has invalid embed domains.")
        try:
            normalized.append(library_privacy.normalize_domain(domain))
        except (ValueError, UnicodeError) as error:
            raise ValueError(label + " has invalid embed domains.") from error
    return dict(visibility=settings["visibility"], embed=settings["embed"],
                domains=sorted(set(normalized)), download=settings["download"])


def _decode_privacy_settings(raw, label):
    return _privacy_settings(_object(_json(raw, label), label), label)


def _valid_sharing_rules(value, label, *, require_base):
    rules = team_sharing_policy._valid_role_rules(value, require_base=require_base)
    if rules is None:
        raise ValueError(label + " are invalid.")
    return rules


def _valid_scope_rules(value, label):
    rules = team_sharing_policy._valid_scope_values(_object(value, label))
    if rules is None:
        raise ValueError(label + " are invalid.")
    return rules


def _encoded_rules(rules):
    return json.dumps(rules, sort_keys=True, separators=(",", ":"))


def _rows(document, key):
    value = document.get(key, [])
    if not isinstance(value, list):
        raise ValueError("Portable governance entry " + key + " is invalid.")
    return value


def _fields(value, label, required, optional=()):
    item = _object(value, label)
    allowed = set(required) | set(optional)
    if not set(required) <= set(item) or set(item) - allowed:
        raise ValueError(label + " has unknown or missing fields.")
    return item


def export_governance(db):
    """Return validated, credential-free workspace governance state for an export archive."""
    data = {}
    if has_table(db, "team_member_suspension"):
        rows = []
        for row in db.execute("SELECT member,reason,at FROM team_member_suspension ORDER BY member"):
            member = _text_field(row["member"], "Stored team suspension")
            reason = row["reason"]
            if not isinstance(reason, str):
                raise ValueError("Stored team suspension has an invalid reason.")
            at = _time_field(row["at"], "Stored team suspension")
            rows.append(dict(member=member, reason=reason, at=at))
        data["team_member_suspension"] = rows

    for table, column in (("team_public_search_policy", "prohibited"),
                          ("team_account_edit_policy", "limited")):
        if not has_table(db, table):
            continue
        rows = []
        for row in db.execute(f"SELECT singleton,{column} FROM {table}"):
            if row["singleton"] != 1 or type(row[column]) is not int or row[column] not in (0, 1):
                raise ValueError("Stored " + table + " is corrupt.")
            rows.append(dict(singleton=1, **{column: row[column]}))
        data[table] = rows

    if has_table(db, "team_sharing_policy"):
        row = db.execute("SELECT revision,rules FROM team_sharing_policy WHERE singleton=1").fetchone()
        if row is None:
            data["team_sharing_policy"] = []
        else:
            revision = _text_field(row["revision"], "Stored sharing policy")
            rules = _valid_sharing_rules(
                _object(_json(row["rules"], "Stored sharing policy"), "Stored sharing policy"),
                "Stored sharing policy rules", require_base=True,
            )
            data["team_sharing_policy"] = [dict(singleton=1, revision=revision, rules=rules)]

    if has_table(db, "team_sharing_policy_scope"):
        seen = set()
        rows = []
        for row in db.execute("SELECT scope,rules FROM team_sharing_policy_scope ORDER BY scope"):
            raw_scope = row["scope"]
            scope = team_sharing_policy.canonical_scope_key(raw_scope)
            if (not isinstance(raw_scope, str) or not scope or len(scope) > 200
                    or any(ord(char) < 32 for char in scope) or scope in seen):
                raise ValueError("Stored sharing policy scopes are corrupt.")
            seen.add(scope)
            rules = _valid_scope_rules(
                _object(_json(row["rules"], "Stored sharing policy scope"),
                        "Stored sharing policy scope"),
                "Stored sharing policy scope rules",
            )
            rows.append(dict(scope=scope, rules=rules))
        data["team_sharing_policy_scope"] = rows

    if has_table(db, "team_ai_policy"):
        row = db.execute("SELECT revision,settings FROM team_ai_policy WHERE singleton=1").fetchone()
        if row is None:
            data["team_ai_policy"] = []
        else:
            revision = _text_field(row["revision"], "Stored AI policy")
            parsed = _object(_json(row["settings"], "Stored AI policy"), "Stored AI policy")
            settings = team_ai_policy._validate_stored_settings(parsed)
            if settings is None:
                raise ValueError("Stored AI policy settings are corrupt.")
            data["team_ai_policy"] = [dict(singleton=1, revision=revision, settings=settings)]

    if has_table(db, "team_group_role"):
        rows = []
        for row in db.execute("SELECT team_group,role FROM team_group_role ORDER BY team_group"):
            group = _text_field(row["team_group"], "Stored group role default")
            if row["role"] not in team_group_roles.ROLES:
                raise ValueError("Stored group role default is invalid.")
            rows.append(dict(team_group=group, role=row["role"]))
        data["team_group_role"] = rows

    if has_table(db, "team_member_role_override"):
        data["team_member_role_override"] = [
            dict(member=_text_field(row["member"], "Stored member role override"))
            for row in db.execute("SELECT member FROM team_member_role_override ORDER BY member")
        ]

    if has_table(db, "library_privacy"):
        columns = _columns(db, "library_privacy")
        policy_column = ",policy_role" if "policy_role" in columns else ""
        rows = []
        for row in db.execute("SELECT work,settings,revision" + policy_column +
                              " FROM library_privacy ORDER BY work"):
            try:
                settings = _decode_privacy_settings(row["settings"], "Stored privacy settings")
            except ValueError:
                continue
            record = dict(
                work=_text_field(row["work"], "Stored privacy state"),
                settings=settings,
                revision=_text_field(row["revision"], "Stored privacy state"),
            )
            if "policy_role" in columns:
                record["policy_role"] = _optional_role(row["policy_role"], "Stored privacy state")
            rows.append(record)
        data["library_privacy"] = rows

    if has_table(db, "library_privacy_change"):
        columns = _columns(db, "library_privacy_change")
        policy_column = ",policy_role" if "policy_role" in columns else ""
        rows = []
        for row in db.execute("SELECT work,settings,revision,approval,listing" + policy_column +
                              " FROM library_privacy_change ORDER BY work"):
            listing = row["listing"]
            if listing is not None and not isinstance(listing, str):
                raise ValueError("Stored pending privacy change is corrupt.")
            record = dict(
                work=_text_field(row["work"], "Stored pending privacy change"),
                settings=_decode_privacy_settings(row["settings"], "Stored pending privacy settings"),
                revision=_text_field(row["revision"], "Stored pending privacy change"),
                approval=_text_field(row["approval"], "Stored pending privacy change"),
                listing=listing,
            )
            if "policy_role" in columns:
                record["policy_role"] = _optional_role(row["policy_role"], "Stored pending privacy change")
            rows.append(record)
        data["library_privacy_change"] = rows

    if has_table(db, "library_folder_privacy"):
        columns = _columns(db, "library_folder_privacy")
        policy_column = ",policy_role" if "policy_role" in columns else ""
        rows = []
        for row in db.execute("SELECT folder,settings" + policy_column +
                              " FROM library_folder_privacy ORDER BY folder"):
            record = dict(
                folder=_text_field(row["folder"], "Stored folder privacy state"),
                settings=_decode_privacy_settings(row["settings"], "Stored folder privacy settings"),
            )
            if "policy_role" in columns:
                record["policy_role"] = _optional_role(row["policy_role"], "Stored folder privacy state")
            rows.append(record)
        data["library_folder_privacy"] = rows

    return data


def _archived_governance(document):
    desired = {}

    if "team_member_suspension" in document:
        rows = []
        seen = set()
        for value in _rows(document, "team_member_suspension"):
            item = _fields(value, "Archived team suspension", ("member", "reason", "at"))
            member = _text_field(item["member"], "Archived team suspension")
            if not isinstance(item["reason"], str) or member in seen:
                raise ValueError("Archived team suspension is invalid.")
            seen.add(member)
            rows.append(dict(member=member, reason=item["reason"],
                             at=_time_field(item["at"], "Archived team suspension")))
        desired["team_member_suspension"] = sorted(rows, key=lambda item: item["member"])

    for table, column in (("team_public_search_policy", "prohibited"),
                          ("team_account_edit_policy", "limited")):
        if table not in document:
            continue
        rows = []
        for value in _rows(document, table):
            item = _fields(value, "Archived " + table, ("singleton", column))
            if item["singleton"] != 1 or type(item[column]) not in (int, bool) or item[column] not in (0, 1):
                raise ValueError("Archived " + table + " is invalid.")
            rows.append(dict(singleton=1, **{column: int(item[column])}))
        if len(rows) > 1:
            raise ValueError("Archived " + table + " has duplicate rows.")
        desired[table] = rows

    if "team_sharing_policy" in document:
        rows = []
        for value in _rows(document, "team_sharing_policy"):
            item = _fields(value, "Archived sharing policy", ("singleton", "revision", "rules"))
            if item["singleton"] != 1:
                raise ValueError("Archived sharing policy is invalid.")
            rows.append(dict(
                singleton=1,
                revision=_text_field(item["revision"], "Archived sharing policy"),
                rules=_valid_sharing_rules(item["rules"], "Archived sharing policy rules", require_base=True),
            ))
        if len(rows) > 1:
            raise ValueError("Archived sharing policy has duplicate rows.")
        desired["team_sharing_policy"] = rows

    if "team_sharing_policy_scope" in document:
        rows = []
        seen = set()
        for value in _rows(document, "team_sharing_policy_scope"):
            item = _fields(value, "Archived sharing policy scope", ("scope", "rules"))
            scope = team_sharing_policy.canonical_scope_key(item["scope"])
            if (not isinstance(item["scope"], str) or not scope or len(scope) > 200
                    or any(ord(char) < 32 for char in scope) or scope in seen):
                raise ValueError("Archived sharing policy scope key is invalid.")
            seen.add(scope)
            rows.append(dict(scope=scope,
                             rules=_valid_scope_rules(item["rules"], "Archived sharing policy scope rules")))
        desired["team_sharing_policy_scope"] = sorted(rows, key=lambda item: item["scope"])

    if "team_ai_policy" in document:
        rows = []
        for value in _rows(document, "team_ai_policy"):
            item = _fields(value, "Archived AI policy", ("singleton", "revision", "settings"))
            if item["singleton"] != 1:
                raise ValueError("Archived AI policy is invalid.")
            settings = team_ai_policy._validate_stored_settings(_object(item["settings"], "Archived AI policy"))
            if settings is None:
                raise ValueError("Archived AI policy settings are invalid.")
            rows.append(dict(singleton=1,
                             revision=_text_field(item["revision"], "Archived AI policy"),
                             settings=settings))
        if len(rows) > 1:
            raise ValueError("Archived AI policy has duplicate rows.")
        desired["team_ai_policy"] = rows

    if "team_group_role" in document:
        rows = []
        seen = set()
        for value in _rows(document, "team_group_role"):
            item = _fields(value, "Archived group role default", ("team_group", "role"))
            group = _text_field(item["team_group"], "Archived group role default")
            if item["role"] not in team_group_roles.ROLES or group in seen:
                raise ValueError("Archived group role default is invalid.")
            seen.add(group)
            rows.append(dict(team_group=group, role=item["role"]))
        desired["team_group_role"] = sorted(rows, key=lambda item: item["team_group"])

    if "team_member_role_override" in document:
        rows = []
        seen = set()
        for value in _rows(document, "team_member_role_override"):
            item = _fields(value, "Archived member role override", ("member",))
            member = _text_field(item["member"], "Archived member role override")
            if member in seen:
                raise ValueError("Archived member role override is duplicated.")
            seen.add(member)
            rows.append(dict(member=member))
        desired["team_member_role_override"] = sorted(rows, key=lambda item: item["member"])

    if "library_privacy" in document:
        rows = []
        seen = set()
        for value in _rows(document, "library_privacy"):
            item = _fields(value, "Archived privacy state", ("work", "settings", "revision"), ("policy_role",))
            work = _text_field(item["work"], "Archived privacy state")
            if work in seen:
                raise ValueError("Archived privacy state is duplicated.")
            seen.add(work)
            rows.append(dict(
                work=work,
                settings=_privacy_settings(item["settings"], "Archived privacy settings"),
                revision=_text_field(item["revision"], "Archived privacy state"),
                policy_role=_optional_role(item.get("policy_role"), "Archived privacy state"),
            ))
        desired["library_privacy"] = sorted(rows, key=lambda item: item["work"])

    if "library_privacy_change" in document:
        rows = []
        seen = set()
        for value in _rows(document, "library_privacy_change"):
            item = _fields(value, "Archived pending privacy change",
                           ("work", "settings", "revision", "approval", "listing"), ("policy_role",))
            work = _text_field(item["work"], "Archived pending privacy change")
            listing = item["listing"]
            if work in seen or (listing is not None and not isinstance(listing, str)):
                raise ValueError("Archived pending privacy change is invalid.")
            seen.add(work)
            rows.append(dict(
                work=work,
                settings=_privacy_settings(item["settings"], "Archived pending privacy settings"),
                revision=_text_field(item["revision"], "Archived pending privacy change"),
                approval=_text_field(item["approval"], "Archived pending privacy change"),
                listing=listing,
                policy_role=_optional_role(item.get("policy_role"), "Archived pending privacy change"),
            ))
        desired["library_privacy_change"] = sorted(rows, key=lambda item: item["work"])

    if "library_folder_privacy" in document:
        rows = []
        seen = set()
        for value in _rows(document, "library_folder_privacy"):
            item = _fields(value, "Archived folder privacy state", ("folder", "settings"), ("policy_role",))
            folder = _text_field(item["folder"], "Archived folder privacy state")
            if folder in seen:
                raise ValueError("Archived folder privacy state is duplicated.")
            seen.add(folder)
            rows.append(dict(
                folder=folder,
                settings=_privacy_settings(item["settings"], "Archived folder privacy settings"),
                policy_role=_optional_role(item.get("policy_role"), "Archived folder privacy state"),
            ))
        desired["library_folder_privacy"] = sorted(rows, key=lambda item: item["folder"])

    return desired


def _require_references(con, desired):
    for item in desired.get("team_member_suspension", []):
        if not con.execute("SELECT 1 FROM team_member WHERE id=?", (item["member"],)).fetchone():
            raise ValueError("Portable governance references a missing team member.")
    for item in desired.get("team_member_role_override", []):
        if not con.execute("SELECT 1 FROM team_member WHERE id=?", (item["member"],)).fetchone():
            raise ValueError("Portable governance references a missing team member.")
    for item in desired.get("team_group_role", []):
        if not con.execute("SELECT 1 FROM team_group WHERE id=?", (item["team_group"],)).fetchone():
            raise ValueError("Portable governance references a missing team group.")
    for item in desired.get("team_ai_policy", []):
        for member in item["settings"].get("member_restrictions", {}):
            if not con.execute("SELECT 1 FROM team_member WHERE id=?", (member,)).fetchone():
                raise ValueError("Portable AI policy references a missing team member.")
    for item in desired.get("team_sharing_policy_scope", []):
        if not con.execute("SELECT 1 FROM library_folder WHERE id=?", (item["scope"],)).fetchone():
            raise ValueError("Portable sharing policy references a missing folder.")
    for item in desired.get("library_folder_privacy", []):
        if not con.execute("SELECT 1 FROM library_folder WHERE id=?", (item["folder"],)).fetchone():
            raise ValueError("Portable folder privacy state references a missing folder.")


def _current_sharing_policy(con):
    row = con.execute("SELECT revision,rules FROM team_sharing_policy WHERE singleton=1").fetchone()
    if row is None:
        return []
    try:
        rules = _valid_sharing_rules(
            _object(_json(row["rules"], "Stored sharing policy"), "Stored sharing policy"),
            "Stored sharing policy rules", require_base=True,
        )
    except ValueError:
        return None
    if not isinstance(row["revision"], str) or not row["revision"]:
        return None
    return [dict(singleton=1, revision=row["revision"], rules=rules)]


def _current_scopes(con):
    rows = []
    seen = set()
    try:
        for row in con.execute("SELECT scope,rules FROM team_sharing_policy_scope ORDER BY scope"):
            raw_scope = row["scope"]
            scope = team_sharing_policy.canonical_scope_key(raw_scope)
            if (not isinstance(raw_scope, str) or not scope or len(scope) > 200
                    or any(ord(char) < 32 for char in scope) or scope in seen):
                return None
            seen.add(scope)
            rules = _valid_scope_rules(
                _object(_json(row["rules"], "Stored sharing policy scope"), "Stored sharing policy scope"),
                "Stored sharing policy scope rules",
            )
            rows.append(dict(scope=scope, rules=rules))
    except ValueError:
        return None
    return sorted(rows, key=lambda item: item["scope"])


def _current_ai_policy(con):
    row = con.execute("SELECT revision,settings FROM team_ai_policy WHERE singleton=1").fetchone()
    if row is None:
        return []
    try:
        parsed = _object(_json(row["settings"], "Stored AI policy"), "Stored AI policy")
        settings = team_ai_policy._validate_stored_settings(parsed)
    except ValueError:
        return None
    if settings is None or not isinstance(row["revision"], str) or not row["revision"]:
        return None
    return [dict(singleton=1, revision=row["revision"], settings=settings)]


def _current_privacy(con, table, columns):
    if table == "library_privacy":
        projection = "work,settings,revision"
        order = "work"
    elif table == "library_privacy_change":
        projection = "work,settings,revision,approval,listing"
        order = "work"
    else:
        projection = "folder,settings"
        order = "folder"
    if "policy_role" in columns:
        projection += ",policy_role"
    has_policy_role = "policy_role" in columns
    rows = []
    try:
        for row in con.execute(f"SELECT {projection} FROM {table} ORDER BY {order}"):
            policy_role = row["policy_role"] if has_policy_role else None
            if has_policy_role:
                _optional_role(policy_role, "Stored privacy state")
            if table == "library_privacy":
                record = dict(
                    work=_text_field(row["work"], "Stored privacy state"),
                    settings=_decode_privacy_settings(row["settings"], "Stored privacy settings"),
                    revision=_text_field(row["revision"], "Stored privacy state"),
                )
            elif table == "library_privacy_change":
                listing = row["listing"]
                if listing is not None and not isinstance(listing, str):
                    return None
                record = dict(
                    work=_text_field(row["work"], "Stored pending privacy change"),
                    settings=_decode_privacy_settings(row["settings"], "Stored pending privacy settings"),
                    revision=_text_field(row["revision"], "Stored pending privacy change"),
                    approval=_text_field(row["approval"], "Stored pending privacy change"),
                    listing=listing,
                )
            else:
                record = dict(
                    folder=_text_field(row["folder"], "Stored folder privacy state"),
                    settings=_decode_privacy_settings(row["settings"], "Stored folder privacy settings"),
                )
            if has_policy_role:
                record["policy_role"] = policy_role
            rows.append(record)
    except (ValueError, sqlite3.Error):
        return None
    return rows


def _write_privacy(con, table, desired, columns):
    con.execute("DELETE FROM " + table)
    for item in desired:
        visibility = item["settings"]["visibility"]
        share_key = secrets.token_urlsafe(24) if visibility != "private" else None
        if table == "library_folder_privacy":
            record = dict(folder=item["folder"], settings=json.dumps(item["settings"], sort_keys=True),
                          password_hash=None, policy_role=item.get("policy_role"))
        elif table == "library_privacy":
            record = dict(
                work=item["work"], settings=json.dumps(item["settings"], sort_keys=True),
                revision=item["revision"], policy_role=item.get("policy_role"),
                password_hash=None, share_key=share_key,
            )
        else:
            record = dict(
                work=item["work"], settings=json.dumps(item["settings"], sort_keys=True),
                revision=item["revision"], approval=item["approval"], listing=item["listing"],
                policy_role=item.get("policy_role"), password_hash=None, share_key=share_key,
            )
        names = [name for name in record if name in columns]
        con.execute("INSERT INTO " + table + " (" + ",".join(names) + ") VALUES (" +
                    ",".join("?" for _ in names) + ")", [record[name] for name in names])
    return len(desired)


def _current_simple(con, table, columns):
    return [dict(row) for row in con.execute("SELECT " + ",".join(columns) +
                                             " FROM " + table + " ORDER BY " + columns[0])]


def _write_simple(con, table, columns, rows, encode=None):
    con.execute("DELETE FROM " + table)
    insert = "INSERT INTO " + table + " (" + ",".join(columns) + ") VALUES (" + \
             ",".join("?" for _ in columns) + ")"
    for row in rows:
        values = [row[column] for column in columns]
        if encode is not None:
            values = encode(columns, values)
        con.execute(insert, values)
    return len(rows)


def restore_governance(archive, database):
    """Restore scrubbed workspace governance state from a checksummed portable archive."""
    archive = Path(archive)
    rights = archive / "rights-and-routes.json"
    try:
        hashes = _object(_json((archive / "SHA256.json").read_text(encoding="utf8"), "Portable checksums"),
                         "Portable checksums")
    except OSError as error:
        raise ValueError("This archive contains no usable portable governance configuration") from error
    if hashes.get(rights.name) != checksum(rights):
        raise ValueError("Portable rights and routes checksum does not match")
    try:
        document = _object(_json(rights.read_text(encoding="utf8"), "Portable rights and routes"),
                           "Portable rights and routes")
    except OSError as error:
        raise ValueError("This archive contains no usable portable governance configuration") from error
    if document.get("schema") != 1:
        raise ValueError("This archive contains no usable portable governance configuration")
    desired = _archived_governance(document)
    counts = {key: 0 for key in COUNT_KEYS}

    with closing(sqlite3.connect(database.resolve().as_uri() + "?mode=rw", uri=True)) as con, con:
        con.row_factory = sqlite3.Row
        con.execute("BEGIN IMMEDIATE")
        owner = con.execute("SELECT institution FROM owner").fetchone()
        if owner is None or owner[0] != document.get("institution"):
            raise ValueError("Portable archive and destination institutions do not match")
        if not desired:
            return counts
        _require_references(con, desired)

        if "team_member_suspension" in desired:
            rows = desired["team_member_suspension"]
            columns = ("member", "reason", "at")
            if _current_simple(con, "team_member_suspension", columns) != rows:
                counts["team_member_suspension"] = _write_simple(
                    con, "team_member_suspension", columns, rows)

        for table, column in (("team_public_search_policy", "prohibited"),
                              ("team_account_edit_policy", "limited")):
            if table not in desired:
                continue
            rows = desired[table]
            columns = ("singleton", column)
            if _current_simple(con, table, columns) != rows:
                counts[table] = _write_simple(con, table, columns, rows)

        if "team_sharing_policy" in desired:
            rows = desired["team_sharing_policy"]
            if _current_sharing_policy(con) != rows:
                counts["team_sharing_policy"] = _write_simple(
                    con, "team_sharing_policy", ("singleton", "revision", "rules"), rows,
                    encode=lambda columns, values: [values[0], values[1], _encoded_rules(values[2])],
                )

        if "team_sharing_policy_scope" in desired:
            rows = desired["team_sharing_policy_scope"]
            if _current_scopes(con) != rows:
                counts["team_sharing_policy_scope"] = _write_simple(
                    con, "team_sharing_policy_scope", ("scope", "rules"), rows,
                    encode=lambda columns, values: [values[0], _encoded_rules(values[1])],
                )

        if "team_ai_policy" in desired:
            rows = desired["team_ai_policy"]
            if _current_ai_policy(con) != rows:
                counts["team_ai_policy"] = _write_simple(
                    con, "team_ai_policy", ("singleton", "revision", "settings"), rows,
                    encode=lambda columns, values: [values[0], values[1], _encoded_rules(values[2])],
                )

        if "team_group_role" in desired:
            rows = desired["team_group_role"]
            columns = ("team_group", "role")
            if _current_simple(con, "team_group_role", columns) != rows:
                counts["team_group_role"] = _write_simple(con, "team_group_role", columns, rows)

        if "team_member_role_override" in desired:
            rows = desired["team_member_role_override"]
            columns = ("member",)
            if _current_simple(con, "team_member_role_override", columns) != rows:
                counts["team_member_role_override"] = _write_simple(
                    con, "team_member_role_override", columns, rows)

        for table in ("library_privacy", "library_privacy_change", "library_folder_privacy"):
            if table not in desired:
                continue
            columns = _columns(con, table)
            rows = desired[table]
            comparable = (rows if "policy_role" in columns
                          else [{key: value for key, value in row.items() if key != "policy_role"}
                                for row in rows])
            if _current_privacy(con, table, columns) != comparable:
                counts[table] = _write_privacy(con, table, rows, columns)
    return counts
