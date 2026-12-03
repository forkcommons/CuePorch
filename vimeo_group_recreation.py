"""Recreate supported Vimeo groups as private, members-only CuePorch drafts.

The source inventory is the only authority. A draft is created only after an
operator signs in to Watch, explicitly confirms the action, and the saved
source video list is complete. Source members, invitations, permissions and
outside-inventory videos are reported but never copied.
"""

import json
import re
import time

from flask import abort

import audience_groups
import library_privacy
import library_trash


SCHEMA = """
CREATE TABLE IF NOT EXISTS vimeo_group_cutover(
    account TEXT NOT NULL,
    source_id TEXT NOT NULL,
    definition TEXT NOT NULL,
    owner TEXT NOT NULL,
    destination TEXT NOT NULL,
    created REAL NOT NULL,
    PRIMARY KEY(account, source_id)
);
"""
SOURCE_ID = re.compile(r"[0-9]{1,24}")
MAX_TITLE = 120
MAX_DESCRIPTION = 1500


def _mapping_rows(con, account):
    return con.execute("""SELECT m.source_id, m.definition, m.owner, m.destination,
            g.slug AS local_slug, g.title AS local_title, g.owner AS local_owner,
            (SELECT COUNT(*) FROM audience_group_video v WHERE v.group_id=g.id) AS local_video_count
        FROM vimeo_group_cutover m LEFT JOIN audience_group g ON g.id=m.destination
        WHERE m.account=? ORDER BY m.source_id""", (account,)).fetchall()


def _definition(group):
    return dict(
        source_id=group["source_id"],
        source_uri=group["uri"],
        title=group.get("title") or "Untitled group",
        description=group.get("description") or "",
        source_privacy=dict(group.get("source_privacy") or {}),
        source_member_count=group.get("source_member_count"),
        source_video_count=group.get("source_video_count"),
        source_members=list(group.get("source_members") or []),
        missing=list(group.get("missing") or []),
        issues=list(group.get("issues") or []),
        membership_complete=bool(group.get("membership_complete")),
    )


def _changed(definition, group):
    changes = []
    if definition.get("title") != (group.get("title") or "Untitled group"):
        changes.append("title")
    if definition.get("description", "") != (group.get("description") or ""):
        changes.append("description")
    if set(definition.get("source_members") or []) != set(group.get("source_members") or []):
        changes.append("video list")
    if dict(definition.get("source_privacy") or {}) != dict(group.get("source_privacy") or {}):
        changes.append("access rules")
    if bool(definition.get("membership_complete")) != bool(group.get("membership_complete")):
        changes.append("video-list completeness")
    if definition.get("source_member_count") != group.get("source_member_count"):
        changes.append("member count")
    return changes


def _recreation(row, group, viewer_id, transferred):
    if row is not None:
        definition = json.loads(row["definition"])
        result = dict(state="mapped", action=None, changed=_changed(definition, group),
                      source_rules=definition.get("source_privacy") or {},
                      missing=definition.get("missing") or [])
        if row["local_slug"] is None:
            result["state"] = "removed locally"
            if viewer_id == row["owner"] and group.get("membership_complete") and transferred:
                result["action"] = "create"
            return result
        if viewer_id is None:
            result["state"] = "saved private draft"
            return result
        if viewer_id != row["local_owner"]:
            result["state"] = "saved draft owned by another viewer"
            return result
        result.update(
            action="open",
            destination=dict(id=row["destination"], slug=row["local_slug"],
                             title=row["local_title"], access="members",
                             video_count=row["local_video_count"]),
        )
        return result
    result = dict(state="ready", action="create", changed=[],
                  source_rules=dict(group.get("source_privacy") or {}),
                  missing=list(group.get("missing") or []))
    if not group.get("membership_complete"):
        result.update(state="source video list incomplete", action=None)
    elif viewer_id is None:
        result.update(state="sign in to create", action=None)
    elif not transferred:
        result.update(state="ready after transfer", action=None)
    return result


def annotate(con, account, groups, viewer_id, transferred):
    """Attach non-authoritative draft status to saved source group records."""
    if not account:
        return
    rows = {row["source_id"]: row for row in _mapping_rows(con, account)}
    for group in groups:
        group["recreation"] = _recreation(rows.get(group.get("source_id")), group, viewer_id, transferred)


def targets(con, account):
    """Return saved draft mappings for reconciliation, keyed by source group."""
    if not account:
        return {}
    return {row["source_id"]: dict(
        definition=json.loads(row["definition"]), owner=row["owner"],
        destination=row["destination"], slug=row["local_slug"],
        title=row["local_title"], video_count=row["local_video_count"],
    ) for row in _mapping_rows(con, account)}


def _eligible_videos(con, group, current):
    videos, skipped = [], []
    for uid in dict.fromkeys(group.get("members") or []):
        work = current.get(uid)
        if (work is None or library_trash.hidden(con, "work", uid)
                or not library_privacy.playback(work) or library_privacy.blocked(con, uid)):
            skipped.append(uid)
        else:
            videos.append(("work", uid))
    return videos, skipped


def _payload(row, created):
    definition = json.loads(row["definition"])
    return dict(
        source_id=row["source_id"],
        state="mapped",
        action="open",
        created=created,
        destination=dict(id=row["destination"], slug=row["local_slug"],
                         title=row["local_title"], access="members",
                         video_count=row["local_video_count"]),
        source_uri=definition.get("source_uri"),
        source_title=definition.get("title"),
        missing=definition.get("missing") or [],
        skipped_videos=definition.get("skipped_videos") or [],
        issues=definition.get("issues") or [],
    )


def create(con, account, group, viewer, current):
    """Create or return the one saved private draft for a source group."""
    source_id = group.get("source_id")
    if not isinstance(source_id, str) or SOURCE_ID.fullmatch(source_id) is None:
        abort(400, "Choose a saved Vimeo group.")
    prior = con.execute("""SELECT m.source_id, m.definition, m.owner, m.destination,
            g.slug AS local_slug, g.title AS local_title, g.owner AS local_owner,
            (SELECT COUNT(*) FROM audience_group_video v WHERE v.group_id=g.id) AS local_video_count
        FROM vimeo_group_cutover m LEFT JOIN audience_group g ON g.id=m.destination
        WHERE m.account=? AND m.source_id=?""", (account, source_id)).fetchone()
    if prior is not None:
        if viewer["id"] not in (prior["owner"], prior["local_owner"]):
            abort(409, "This source group already has a private draft owned by another viewer.")
        if prior["local_slug"] is not None:
            return _payload(prior, False)
    if not group.get("membership_complete"):
        abort(409, "CuePorch will not create a private group from an incomplete source video list.")
    title = (group.get("title") or "Untitled group").strip()[:MAX_TITLE] or "Untitled group"
    description = (group.get("description") or "").strip()[:MAX_DESCRIPTION]
    videos, skipped = _eligible_videos(con, group, current)
    draft = audience_groups.create_private_draft(
        con, viewer["id"], "vimeo-group-" + source_id, title, description, videos,
    )
    if draft is None:
        abort(409, "A group already uses the private draft link name. Rename it before recreating this group.")
    definition = _definition(group)
    definition["skipped_videos"] = skipped
    definition["destination_videos"] = [uid for _, uid in videos]
    now = time.time()
    con.execute("""INSERT INTO vimeo_group_cutover(account,source_id,definition,owner,destination,created)
        VALUES(?,?,?,?,?,?) ON CONFLICT(account,source_id) DO UPDATE SET
        definition=excluded.definition, owner=excluded.owner,
        destination=excluded.destination, created=excluded.created""",
                (account, source_id, json.dumps(definition), viewer["id"], draft["id"], now))
    saved = con.execute("""SELECT m.source_id, m.definition, m.owner, m.destination,
            g.slug AS local_slug, g.title AS local_title, g.owner AS local_owner,
            (SELECT COUNT(*) FROM audience_group_video v WHERE v.group_id=g.id) AS local_video_count
        FROM vimeo_group_cutover m JOIN audience_group g ON g.id=m.destination
        WHERE m.account=? AND m.source_id=?""", (account, source_id)).fetchone()
    return _payload(saved, True)
