"""Workspace directory for CuePorch services with independently owned data."""

import json
import os
import secrets
import uuid
from urllib.parse import urlsplit

from flask import abort, render_template, request
import requests

from browser_account_security import TOKEN, is_loopback, json_mutation, private, same_origin, secure_site, token_hash
from library_analytics import source_origin


SCHEMA = """
CREATE TABLE IF NOT EXISTS team_workspace_link(
 id TEXT PRIMARY KEY, name TEXT NOT NULL, origin TEXT NOT NULL UNIQUE, revision TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS team_workspace_link_group(
 workspace TEXT NOT NULL REFERENCES team_workspace_link(id) ON DELETE CASCADE,
 team_group TEXT NOT NULL REFERENCES team_group(id) ON DELETE CASCADE,
 PRIMARY KEY(workspace,team_group));
CREATE INDEX IF NOT EXISTS team_workspace_link_group_by_group ON team_workspace_link_group(team_group,workspace);
CREATE TABLE IF NOT EXISTS team_workspace_group_grant(
 team_group TEXT PRIMARY KEY REFERENCES team_group(id) ON DELETE CASCADE,
 issuer TEXT NOT NULL, token_hash TEXT NOT NULL UNIQUE, revision TEXT NOT NULL);
"""
GROUP_POLICY = "/api/workspace-policy/group"
OWNER_POLICY = "/api/team/workspace-policy"
GRANT_PREFIX = "cpwg_"
MAX_MEMBERS = 1000
LOCAL_GROUPS = """SELECT g.id,g.name,g.revision FROM team_group g
    WHERE NOT EXISTS (SELECT 1 FROM team_scim_group WHERE team_group=g.id)
      AND NOT EXISTS (SELECT 1 FROM team_saml_group WHERE team_group=g.id)"""


def revoke_policy_grants(con, group=None):
    groups = con.execute("SELECT team_group FROM team_workspace_group_grant WHERE ? IS NULL OR team_group=?", (group, group))
    values = [(row[0],) for row in groups]
    con.executemany("DELETE FROM team_group_member WHERE team_group=?", values)
    con.executemany("UPDATE team_group SET revision=lower(hex(randomblob(16))) WHERE id=?", values)
    con.executemany("DELETE FROM team_workspace_group_grant WHERE team_group=?", values)


def valid_grant(token):
    return isinstance(token, str) and token.startswith(GRANT_PREFIX) and TOKEN.fullmatch(token[len(GRANT_PREFIX):])


def directory_issuer(con):
    from team_saml import configured

    _, settings = configured(con)
    issuer = settings["entity_id"]
    return issuer if settings["enabled"] and con.execute(
        "SELECT 1 FROM team_scim_token WHERE issuer=?", (issuer,),
    ).fetchone() else None


def approved_policy_hosts():
    return {source_origin(value) for value in os.getenv("CUEPORCH_ORGANIZATION_POLICY_ORIGINS", "").split()
            if value.startswith("https://") and source_origin(value) == value.rstrip("/")}


def exchange_policy(address, token, method="GET", payload=None):
    try:
        with requests.Session() as session:
            session.trust_env = False
            with session.request(method, address + GROUP_POLICY, json=payload,
                                 headers={"Authorization": "Bearer " + token}, allow_redirects=False,
                                 timeout=(2, 5), verify=os.getenv("REQUESTS_CA_BUNDLE") or True,
                                 stream=True) as response:
                if response.status_code in (401, 403):
                    abort(403, "The destination declined this group grant.")
                if response.status_code == 409:
                    abort(409, "The destination group changed or uses a different directory. Reload and try again.")
                if response.status_code != 200:
                    abort(502, "The destination did not accept the group update.")
                raw = bytearray()
                for chunk in response.iter_content(4096):
                    raw.extend(chunk)
                    if len(raw) > 4096:
                        abort(502, "The destination returned an invalid group response.")
                return json.loads(raw)
    except (requests.RequestException, ValueError):
        abort(502, "Could not read a group response from the destination workspace.")


def linked_workspaces(con, member):
    return [dict(row) for row in con.execute("""SELECT name,origin FROM team_workspace_link link
        WHERE ? IN ('owner','admin') OR EXISTS (
            SELECT 1 FROM team_workspace_link_group scope
            JOIN team_group_member membership ON membership.team_group=scope.team_group
            WHERE scope.workspace=link.id AND membership.member=?
        ) ORDER BY name COLLATE NOCASE,origin""", (member["role"], member["id"]))]


def canonical_origin(value, secure):
    if not isinstance(value, str) or not 1 <= len(value) <= 512 or any(
        char.isspace() or ord(char) < 32 or char in "\\%@" for char in value
    ):
        abort(400, "Enter a complete CuePorch workspace origin.")
    address = source_origin(value)
    if address == "Unknown":
        abort(400, "Enter a complete CuePorch workspace origin.")
    parsed = urlsplit(value)
    if parsed.query or parsed.fragment or parsed.path not in ("", "/") or parsed.port == 0:
        abort(400, "Use the workspace origin without a page path, query or fragment.")
    if parsed.scheme != "https" and (secure or not is_loopback(parsed.hostname)):
        abort(400, "Use HTTPS for a hosted workspace.")
    if address == source_origin(("https://" if secure else "http://") + request.host):
        abort(400, "Choose a different workspace.")
    return address


def register(app, tx, origin, manager, owner, note):
    @app.get(OWNER_POLICY)
    def workspace_policy_directory():
        same_origin(secure_site(origin))
        with tx() as con:
            owner(con)
            issuer = directory_issuer(con)
            grants = [dict(row) for row in con.execute("""SELECT g.id,g.name,p.revision FROM team_group g
                JOIN team_workspace_group_grant p ON p.team_group=g.id ORDER BY g.name COLLATE NOCASE""")]
            groups = [dict(row) for row in con.execute("SELECT * FROM (" + LOCAL_GROUPS + ") g WHERE NOT EXISTS "
                "(SELECT 1 FROM team_workspace_group_grant WHERE team_group=g.id) AND NOT EXISTS "
                "(SELECT 1 FROM team_group_member WHERE team_group=g.id) ORDER BY g.name COLLATE NOCASE")]
            sources = [dict(row) for row in con.execute("""SELECT g.id,g.name FROM team_group g
                JOIN team_scim_group s ON s.team_group=g.id WHERE s.issuer=? AND s.external_id<>''
                ORDER BY g.name COLLATE NOCASE""", (issuer,))]
            approved = approved_policy_hosts()
            destinations = [dict(row) for row in con.execute("SELECT id,name,origin FROM team_workspace_link ORDER BY name COLLATE NOCASE")
                            if row["origin"] in approved]
        return private(dict(available=bool(issuer and origin.startswith("https://")), grants=grants, groups=groups,
                            sources=sources, destinations=destinations))

    @app.route(OWNER_POLICY + "/grants/<uuid:group>", methods=("POST", "DELETE"))
    def manage_workspace_policy_grant(group):
        body = json_mutation(secure_site(origin), "X-CuePorch-Team")
        uid = str(group)
        with tx() as con:
            actor = owner(con)
            if request.method == "DELETE":
                grant = con.execute("SELECT revision FROM team_workspace_group_grant WHERE team_group=?", (uid,)).fetchone()
                if grant is None or body.get("revision") != grant["revision"]:
                    abort(409, "Reload the group grant before revoking it.")
                revoke_policy_grants(con, uid)
                note(con, actor, "workspace_group_grant_revoked", uid)
                return private("", 204)
            issuer = directory_issuer(con)
            if not issuer or not origin.startswith("https://"):
                abort(409, "Enable SAML and SCIM on the workspace HTTPS address first.")
            local = con.execute("SELECT revision FROM (" + LOCAL_GROUPS + ") WHERE id=?", (uid,)).fetchone()
            if (local is None or body.get("revision") != local["revision"]
                    or con.execute("SELECT 1 FROM team_group_member WHERE team_group=?", (uid,)).fetchone()
                    or con.execute("SELECT 1 FROM team_workspace_group_grant WHERE team_group=?", (uid,)).fetchone()):
                abort(409, "Reload the list and choose an empty local group.")
            token = GRANT_PREFIX + secrets.token_urlsafe(32)
            con.execute("INSERT INTO team_workspace_group_grant VALUES(?,?,?,?)",
                        (uid, issuer, token_hash(token), uuid.uuid4().hex))
            con.execute("UPDATE team_group SET revision=lower(hex(randomblob(16))) WHERE id=?", (uid,))
            note(con, actor, "workspace_group_grant_issued", uid)
        return private(dict(token=token), 201)

    @app.route(GROUP_POLICY, methods=("GET", "PUT"))
    def workspace_policy_members():
        if not origin.startswith("https://") or source_origin("https://" + request.host) != origin or not secure_site(origin):
            abort(404)
        supplied = request.headers.get("Authorization", "").removeprefix("Bearer ")
        if not valid_grant(supplied):
            abort(401)
        request.max_content_length = MAX_MEMBERS * 1536 + 8192
        with tx() as con:
            grant = con.execute("SELECT * FROM team_workspace_group_grant WHERE token_hash=?", (token_hash(supplied),)).fetchone()
            if grant is None or grant["issuer"] != directory_issuer(con):
                abort(401)
            if request.method in ("GET", "HEAD"):
                return private(dict(revision=grant["revision"], issuer=grant["issuer"]))
            body = request.get_json()
            if not isinstance(body, dict) or body.get("issuer") != grant["issuer"] or body.get("revision") != grant["revision"]:
                abort(409)
            values = body.get("members")
            if not isinstance(values, list) or len(values) > MAX_MEMBERS or any(
                not isinstance(value, str) or not 1 <= len(value) <= 256 for value in values
            ):
                abort(422)
            selected = set(values)
            applied = [row["member"] for row in con.execute("""SELECT s.member,s.external_id FROM team_scim_user s
                JOIN team_member m ON m.id=s.member WHERE s.issuer=? AND s.deleted=0 AND m.removed IS NULL
                AND m.role<>'owner' AND s.external_id<>''""", (grant["issuer"],)) if row["external_id"] in selected]
            group = grant["team_group"]
            con.execute("DELETE FROM team_group_member WHERE team_group=?", (group,))
            con.executemany("INSERT INTO team_group_member VALUES(?,?)", [(group, member) for member in applied])
            con.execute("UPDATE team_group SET revision=lower(hex(randomblob(16))) WHERE id=?", (group,))
            con.execute("UPDATE team_workspace_group_grant SET revision=? WHERE team_group=?", (uuid.uuid4().hex, group))
            note(con, "workspace-policy", "workspace_group_membership_applied", group, str(len(applied)))
        return private(dict(applied=len(applied), unmatched=len(selected) - len(applied)))

    @app.post(OWNER_POLICY + "/apply")
    def apply_workspace_policy():
        body = json_mutation(secure_site(origin), "X-CuePorch-Team")
        token = body.get("token")
        if not valid_grant(token) or any(
            not isinstance(body.get(field), str) for field in ("workspace", "group")
        ):
            abort(422, "Choose a linked destination, directory group and destination grant.")
        with tx() as con:
            actor = owner(con)
            if not origin.startswith("https://") or not directory_issuer(con):
                abort(409, "Enable SAML and SCIM on the workspace HTTPS address first.")
            link = con.execute("SELECT origin FROM team_workspace_link WHERE id=?", (body["workspace"],)).fetchone()
            if not link or link["origin"] == origin or link["origin"] not in approved_policy_hosts():
                abort(422, "Choose an approved linked HTTPS workspace.")
            address = link["origin"]
        remote = exchange_policy(address, token)
        if not isinstance(remote, dict) or not isinstance(remote.get("revision"), str):
            abort(502, "The destination returned an invalid group revision.")
        with tx() as con:
            owner(con)
            issuer = directory_issuer(con)
            if not con.execute("SELECT 1 FROM team_workspace_link WHERE id=? AND origin=?", (body["workspace"], address)).fetchone():
                abort(409, "The linked workspace changed before the group could be sent.")
            if not issuer or remote.get("issuer") != issuer or not con.execute(
                "SELECT 1 FROM team_scim_group WHERE team_group=? AND issuer=? AND external_id<>''", (body["group"], issuer),
            ).fetchone():
                abort(409, "Choose a group from the directory trusted by both workspaces.")
            members = [row[0] for row in con.execute("""SELECT s.external_id FROM team_group_member g
                JOIN team_scim_user s ON s.member=g.member JOIN team_member m ON m.id=g.member
                WHERE g.team_group=? AND s.issuer=? AND s.deleted=0 AND m.removed IS NULL""",
                (body["group"], issuer))]
        if "" in members:
            abort(409, "The source group contains active users without a directory external ID.")
        if len(members) > MAX_MEMBERS:
            abort(422, f"Choose a directory group with up to {MAX_MEMBERS} active members.")
        if address not in approved_policy_hosts():
            abort(409, "This workspace is no longer an approved destination.")
        result = exchange_policy(address, token, "PUT", dict(issuer=issuer, revision=remote["revision"], members=members))
        if (not isinstance(result, dict) or any(type(result.get(key)) is not int or result[key] < 0
                                               for key in ("applied", "unmatched"))
                or result["applied"] + result["unmatched"] != len(members)):
            abort(502, "The destination did not confirm the group update.")
        with tx() as con:
            note(con, actor, "workspace_group_policy_sent", body["workspace"], str(result["applied"]))
        return private({key: result[key] for key in ("applied", "unmatched")})

    @app.get("/team/workspaces")
    def workspace_directory_page():
        secure_site(origin)
        return private(render_template("team_workspaces.html"))

    @app.get("/api/team/workspace-links")
    def workspace_directory():
        with tx() as con:
            manager(con)
            links = {row["id"]: dict(row, groups=[]) for row in con.execute(
                "SELECT id,name,origin,revision FROM team_workspace_link ORDER BY name COLLATE NOCASE,origin")}
            groups = [dict(row) for row in con.execute("SELECT id,name FROM team_group ORDER BY name COLLATE NOCASE")]
            for workspace, group in con.execute("SELECT workspace,team_group FROM team_workspace_link_group"):
                links[workspace]["groups"].append(group)
        return private(dict(workspaces=list(links.values()), groups=groups))

    @app.post("/api/team/workspace-links")
    @app.route("/api/team/workspace-links/<uuid:link>", methods=("PUT", "DELETE"))
    def save_workspace_link(link=None):
        secure = secure_site(origin)
        body = json_mutation(secure, "X-CuePorch-Team")
        uid = str(link or uuid.uuid4())
        with tx() as con:
            actor = manager(con)
            if link:
                current = con.execute("SELECT name,revision FROM team_workspace_link WHERE id=?", (uid,)).fetchone()
                if current is None:
                    abort(404)
                if body.get("revision") != current["revision"]:
                    abort(409, "This workspace link changed. Reload it before saving.")
            if request.method == "DELETE":
                con.execute("DELETE FROM team_workspace_link_group WHERE workspace=?", (uid,))
                con.execute("DELETE FROM team_workspace_link WHERE id=?", (uid,))
                note(con, actor, "workspace_link_removed", uid, current["name"])
                return private("", 204)
            name = body.get("name")
            if not isinstance(name, str) or not 1 <= len(name.strip()) <= 32:
                abort(400, "Enter a workspace name of up to 32 characters.")
            address = canonical_origin(body.get("origin"), secure)
            if con.execute("SELECT 1 FROM team_workspace_link WHERE origin=? AND id<>?", (address, uid)).fetchone():
                abort(409, "This workspace origin is already listed.")
            groups = body.get("groups")
            if not isinstance(groups, list) or any(not isinstance(group, str) for group in groups):
                abort(400, "Choose groups for this workspace.")
            selection = set(groups)
            if not selection <= {row[0] for row in con.execute("SELECT id FROM team_group")}:
                abort(409, "Reload the workspace links. Some groups are unavailable.")
            con.execute("""INSERT INTO team_workspace_link VALUES(?,?,?,?) ON CONFLICT(id)
                DO UPDATE SET name=excluded.name,origin=excluded.origin,revision=excluded.revision""",
                (uid, name.strip(), address, uuid.uuid4().hex))
            con.execute("DELETE FROM team_workspace_link_group WHERE workspace=?", (uid,))
            con.executemany("INSERT INTO team_workspace_link_group VALUES(?,?)", [(uid, group) for group in selection])
            note(con, actor, "workspace_link_saved", uid, name.strip())
        return private(dict(id=uid), 200 if link else 201)
