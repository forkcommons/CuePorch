"""Installation capacity and usage for the workspace Owner."""

from datetime import datetime, timedelta, timezone
import os
import re
import shutil

from flask import abort

import ai_usage
from browser_account_security import private, same_origin, secure_site
from library_upload import max_upload_bytes
from library_privacy import decode_settings, playback, unrestricted_for_search
from governance_errors import PolicyIntegrityError
import creator_private_mode
import media_bandwidth
import team_ai_policy
import vimeo_privacy
from team_group_roles import EFFECTIVE_ROLE, ROLES


def storage_exempt_objects(con, works):
    public = {}
    for work, raw in con.execute("""
        SELECT p.work,p.settings FROM library_privacy p
        WHERE NOT EXISTS (SELECT 1 FROM library_deleted_item d WHERE d.kind='work' AND d.item=p.work)
          AND NOT EXISTS (SELECT 1 FROM case_hold h WHERE h.active=1 AND h.work=p.work)
          AND NOT EXISTS (SELECT 1 FROM route r WHERE r.public_record=1 AND r.slug=p.work)
          AND NOT EXISTS (SELECT 1 FROM library_peer_handoff h WHERE h.work=p.work AND h.state='pending')
    """):
        settings = decode_settings(raw)
        if settings and settings["visibility"] == "public" and settings["embed"] == "disabled":
            public[work] = settings
    if not public:
        return set()
    restricted = creator_private_mode.restricted_works(con)
    exempt, counted = set(), set()
    for work in works:
        uid = work["id"]
        settings = public.get(uid)
        eligible = (settings and uid not in restricted and work.get("asset_type", "video") == "video"
                    and playback(work) and vimeo_privacy.permits(work, settings)
                    and unrestricted_for_search(con, uid))
        (exempt if eligible else counted).update(file["sha256"] for file in work["files"])
        counted.update(file["sha256"] for version in work.get("versions_history", []) for file in version["files"])
    return exempt - counted


def archive_storage(root, exempt=()):
    objects_dir = root / "objects"
    count = size = exempt_size = 0
    if objects_dir.is_dir():
        with os.scandir(objects_dir) as entries:
            for entry in entries:
                if not re.fullmatch(r"[0-9a-f]{64}", entry.name):
                    continue
                try:
                    if entry.is_file(follow_symlinks=False):
                        object_size = entry.stat(follow_symlinks=False).st_size
                        size += object_size
                        count += 1
                        if entry.name in exempt:
                            exempt_size += object_size
                except FileNotFoundError:
                    continue
    volume = shutil.disk_usage(objects_dir if objects_dir.is_dir() else root)
    return dict(archive_objects=count, archive_object_bytes=size, host_volume_free_bytes=volume.free,
                managed_storage_bytes=size - exempt_size, managed_storage_exempt_bytes=exempt_size,
                host_volume_used_bytes=volume.used, host_volume_total_bytes=volume.total)


def team_counts(con):
    roles = dict.fromkeys(("owner", *ROLES), 0)
    roles.update(con.execute(f"""SELECT {EFFECTIVE_ROLE} AS effective_role, count(*)
        FROM team_member m WHERE removed IS NULL GROUP BY 1"""))
    return dict(active=sum(roles.values()), roles=roles)


def register(app, tx, root, origin, operator_name, team_member, read_works):
    def require_owner(con):
        same_origin(secure_site(origin))
        actor = operator_name(con)
        member = team_member(con)
        if not actor or (member and member["role"] != "owner"):
            abort(403, "Open capacity with the workspace Owner or installation credential.")

    @app.get("/api/library/storage")
    def library_storage():
        with tx() as con:
            require_owner(con)
            exempt = storage_exempt_objects(con, read_works())
        return private(archive_storage(root, exempt))

    @app.get("/api/workspace/capacity")
    def workspace_capacity():
        try:
            with tx() as con:
                require_owner(con)
                team = team_counts(con)
                last = datetime.now(timezone.utc).date()
                first = last - timedelta(days=29)
                bandwidth = media_bandwidth.report(con, first, last, (), "month", {}, {})["totals"]
                ai = ai_usage.summary(con, team_ai_policy.load(con)[1]["result_limit"])
                exempt = storage_exempt_objects(con, read_works())
        except PolicyIntegrityError:
            abort(503, "The workspace AI settings are unreadable. Restore valid settings before continuing.")
        return private(dict(storage=archive_storage(root, exempt), max_upload_bytes=max_upload_bytes(),
                            team=team, bandwidth=bandwidth,
                            ai=dict(completed=ai["completed"], limit=ai["limit"])))
