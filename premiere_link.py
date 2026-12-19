"""Short-lived, workspace-bound access for the Premiere UXP panel."""

import hmac
import re
import secrets
from hashlib import sha256
from time import time

from flask import abort, render_template, request, send_file

from browser_account_security import json_mutation, private, same_origin, secure_site, token_hash, workspace_session
from catalog import video_version_key
import creator_private_mode
import library_privacy
import library_protected_media
import media_bandwidth
import team_accounts


SCHEMA = """
CREATE TABLE IF NOT EXISTS premiere_link(
 actor TEXT PRIMARY KEY, digest TEXT NOT NULL UNIQUE, session TEXT, operator_digest TEXT,
 expires INTEGER NOT NULL, replace_allowed INTEGER NOT NULL);
"""
CREDENTIAL = re.compile(r"Bearer cp_premiere_([A-Za-z0-9_-]{43})")
LIFETIME = 30 * 60
PREFIX = "/api/integrations/premiere"


def register(app, tx, origin, staff, team_member, sharing_access, operator_keys, root,
             read_works, title_for, replace_video):
    def use(con, *, write=False, work=None, check_outbound=True):
        secure_site(origin)
        match = CREDENTIAL.fullmatch(request.headers.get("Authorization", ""))
        if not match:
            abort(401)
        link = con.execute("SELECT * FROM premiere_link WHERE digest=? AND expires>?",
                           (token_hash(match[1]), int(time()))).fetchone()
        if not link:
            abort(401)
        member = None
        if link["session"]:
            member = team_accounts.current_digest(con, link["session"], touch=False)
            if not member or team_accounts.actor_id(member) != link["actor"] or member["role"] not in team_accounts.MANAGERS:
                abort(403)
        else:
            operator_key = operator_keys.get(link["actor"])
            if not operator_key or not hmac.compare_digest(link["operator_digest"], sha256(operator_key.encode()).hexdigest()):
                abort(403)
        if check_outbound:
            rules = sharing_access(con, member, work=work) if work is not None else sharing_access(con, member)
            if not rules["outbound"] or write and not link["replace_allowed"]:
                abort(403)
        elif write and not link["replace_allowed"]:
            abort(403)
        return link, member

    def media(con, work):
        uid = work["id"]
        if (work.get("asset_type", "video") != "video" or library_privacy.blocked(con, uid)
                or creator_private_mode.restricted(con, uid) or library_protected_media.managed(con, uid)):
            return None
        return next((asset for asset in work["files"] if asset["role"] == "playback" and asset["format"] == "mp4"
                     and (root / "objects" / asset["sha256"]).is_file()), None)

    def selected(con, uid):
        work = next((work for work in read_works() if work["id"] == uid), None)
        asset = media(con, work) if work else None
        if not asset:
            abort(404)
        return work, asset

    @app.get("/operator/premiere")
    def premiere_link_page():
        secure_site(origin)
        return private(render_template("premiere_link.html"))

    @app.route("/api/operator/premiere/link", methods=["POST", "DELETE"])
    def premiere_link_settings():
        secure = secure_site(origin)
        same_origin(secure)
        actor = staff()
        if request.method == "DELETE":
            with tx() as con:
                con.execute("DELETE FROM premiere_link WHERE actor=?", (actor,))
            return private("", 204)
        body = json_mutation(secure, "X-CuePorch-Team")
        replace = body.get("replace", False)
        if type(replace) is not bool:
            abort(400)
        secret = secrets.token_urlsafe(32)
        expires = int(time()) + LIFETIME
        with tx() as con:
            member = team_member(con)
            if member and (team_accounts.actor_id(member) != actor or member["role"] not in team_accounts.MANAGERS):
                abort(403)
            if not member and actor not in operator_keys:
                abort(403)
            if not sharing_access(con, member)["outbound"]:
                abort(403)
            session = workspace_session("team", secure) if member else None
            operator_digest = sha256(operator_keys[actor].encode()).hexdigest() if not member else None
            con.execute("DELETE FROM premiere_link WHERE expires<=? OR actor=?", (int(time()), actor))
            con.execute("INSERT INTO premiere_link VALUES(?,?,?,?,?,?)",
                        (actor, token_hash(secret), session, operator_digest, expires, replace))
            team_accounts.note(con, actor, "premiere_link_created", actor)
        return private(dict(token="cp_premiere_" + secret, expires_at=expires), 201)

    @app.delete(PREFIX + "/link")
    def premiere_unlink():
        with tx() as con:
            link, _ = use(con)
            con.execute("DELETE FROM premiere_link WHERE digest=?", (link["digest"],))
        return private("", 204)

    @app.get(PREFIX + "/videos")
    def premiere_videos():
        query = request.args.get("q", "").strip().casefold()[:128]
        with tx() as con:
            link, member = use(con, check_outbound=False)
            entries = []
            for work in read_works():
                if not media(con, work):
                    continue
                if not sharing_access(con, member, work=work["id"])["outbound"]:
                    continue
                title = title_for(con, work)
                if query in title.casefold():
                    entries.append(dict(id=work["id"], title=title, current=video_version_key(work),
                                        replace=bool(link["replace_allowed"] and
                                                     not library_privacy.protected_route(con, work["id"]))))
                if len(entries) == 100:
                    break
        return private(dict(videos=entries))

    @app.get(PREFIX + "/videos/<uid>/media")
    def premiere_media(uid):
        with tx() as con:
            use(con, work=uid)
            work, asset = selected(con, uid)
            if request.args.get("current") != video_version_key(work):
                abort(409)
        response = private(send_file(root / "objects" / asset["sha256"], mimetype="video/mp4", conditional=True))
        response.headers["X-Content-Type-Options"] = "nosniff"
        return media_bandwidth.measure(response, tx, uid)

    @app.post(PREFIX + "/videos/<uid>/replace")
    def premiere_replace(uid):
        def guard(con):
            use(con, write=True, work=uid)
            selected(con, uid)
            if library_privacy.protected_route(con, uid):
                abort(403)

        with tx() as con:
            guard(con)
        return private(replace_video(uid, guard))
