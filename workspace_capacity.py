"""Installation capacity and usage for the workspace Owner."""

from datetime import datetime, timedelta, timezone
import os
import re
import shutil

from flask import abort

import ai_usage
from browser_account_security import private, same_origin, secure_site
from library_upload import max_upload_bytes
import media_bandwidth
import team_ai_policy
from team_group_roles import EFFECTIVE_ROLE, ROLES


def archive_storage(root):
    objects_dir = root / "objects"
    count = size = 0
    if objects_dir.is_dir():
        with os.scandir(objects_dir) as entries:
            for entry in entries:
                if not re.fullmatch(r"[0-9a-f]{64}", entry.name):
                    continue
                try:
                    if entry.is_file(follow_symlinks=False):
                        size += entry.stat(follow_symlinks=False).st_size
                        count += 1
                except FileNotFoundError:
                    continue
    volume = shutil.disk_usage(objects_dir if objects_dir.is_dir() else root)
    return dict(archive_objects=count, archive_object_bytes=size, host_volume_free_bytes=volume.free,
                host_volume_used_bytes=volume.used, host_volume_total_bytes=volume.total)


def team_counts(con):
    roles = dict.fromkeys(("owner", *ROLES), 0)
    roles.update(con.execute(f"""SELECT {EFFECTIVE_ROLE} AS effective_role, count(*)
        FROM team_member m WHERE removed IS NULL GROUP BY 1"""))
    return dict(active=sum(roles.values()), roles=roles)


def register(app, tx, root, origin, operator_name, team_member):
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
        return private(archive_storage(root))

    @app.get("/api/workspace/capacity")
    def workspace_capacity():
        with tx() as con:
            require_owner(con)
            team = team_counts(con)
            last = datetime.now(timezone.utc).date()
            first = last - timedelta(days=29)
            bandwidth = media_bandwidth.report(con, first, last, (), "month", {}, {})["totals"]
            ai = ai_usage.summary(con, team_ai_policy.load(con)[1]["result_limit"])
        return private(dict(storage=archive_storage(root), max_upload_bytes=max_upload_bytes(),
                            team=team, bandwidth=bandwidth,
                            ai=dict(completed=ai["completed"], limit=ai["limit"])))
