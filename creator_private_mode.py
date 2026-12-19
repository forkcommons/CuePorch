"""Account-wide Watch ceiling for a creator's explicitly owned works."""

from hashlib import sha256
import json


SCHEMA = """
CREATE TABLE IF NOT EXISTS creator_private_mode(
 member TEXT PRIMARY KEY, enabled INTEGER NOT NULL CHECK(enabled IN (0,1)), revision TEXT NOT NULL);
"""

WORK_SCOPE = """FROM team_owned_work o JOIN creator_private_mode m ON m.member=o.member
    WHERE NOT EXISTS (SELECT 1 FROM route r WHERE r.slug=o.work AND r.public_record=1)"""


def enabled(con, member):
    return con.execute("SELECT 1 FROM creator_private_mode WHERE member=? AND enabled=1", (member,)).fetchone() is not None


def work_state(con, uid):
    return con.execute("SELECT m.enabled,m.revision " + WORK_SCOPE + " AND o.work=?", (uid,)).fetchone()


def restricted(con, uid):
    state = work_state(con, uid)
    return bool(state and state["enabled"])


def restricted_works(con):
    return {row[0] for row in con.execute("SELECT o.work " + WORK_SCOPE + " AND m.enabled=1")}


def preview(con, member):
    row = con.execute("SELECT enabled,revision FROM creator_private_mode WHERE member=?", (member,)).fetchone()
    works = con.execute("""SELECT o.work,p.revision,
        CASE WHEN json_valid(p.settings) THEN
            CASE WHEN json_type(p.settings)='object' THEN json_extract(p.settings,'$.visibility') END
        END AS visibility,
        EXISTS(SELECT 1 FROM route r WHERE r.slug=o.work AND r.kind='work' AND r.public_record=0) AS hosted,
        (SELECT c.revision FROM library_privacy_change c WHERE c.work=o.work) AS pending
        FROM team_owned_work o LEFT JOIN library_privacy p ON p.work=o.work WHERE o.member=?
        AND NOT EXISTS(SELECT 1 FROM route r WHERE r.slug=o.work AND r.public_record=1) ORDER BY o.work""",
        (member,)).fetchall()
    profile = con.execute("SELECT revision,visible FROM creator_profile WHERE member=?", (member,)).fetchone()
    stamp = [tuple(row) if row else None, tuple(profile) if profile else None, [tuple(work) for work in works]]
    return dict(enabled=bool(row and row["enabled"]),
                revision=sha256(json.dumps(stamp).encode()).hexdigest(),
                owned=len(works),
                public=sum(work["visibility"] == "public" or (work["revision"] is None and work["hosted"])
                           for work in works),
                profile_revision=profile["revision"] if profile else "",
                profile_published=bool(profile and profile["visible"]))
