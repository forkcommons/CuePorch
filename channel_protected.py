import uuid
from flask import abort

SCHEMA = """
CREATE TABLE IF NOT EXISTS channel_playback_grant (
    channel_id       TEXT NOT NULL,
    work             TEXT NOT NULL,
    privacy_revision TEXT NOT NULL,
    revision         TEXT NOT NULL,
    approval         TEXT NOT NULL,
    access           TEXT NOT NULL,
    PRIMARY KEY (channel_id, work)
);
"""


def current(con, channel_id, work, privacy_revision, channel_access):
    row = con.execute(
        "SELECT g.revision FROM channel_playback_grant g "
        "JOIN action a ON a.id = g.approval AND a.status = 'eligible' "
        "WHERE g.channel_id = ? AND g.work = ? "
        "AND g.privacy_revision = ? AND g.access = ?",
        (channel_id, work, privacy_revision, channel_access),
    ).fetchone()
    return row[0] if row else None


def list_grants(con, channel_id):
    return con.execute(
        "SELECT g.work, g.revision, g.access AS scope, a.status "
        "FROM channel_playback_grant g "
        "JOIN action a ON a.id = g.approval "
        "WHERE g.channel_id = ?",
        (channel_id,),
    ).fetchall()


def _mark_waiting(con, approval_ids):
    for aid in approval_ids:
        con.execute(
            "UPDATE action SET status = 'rejected', decision = 'superseded' "
            "WHERE id = ? AND status = 'waiting'",
            (aid,),
        )


def save(con, channel_id, work, privacy_revision, channel_access,
         expected_grant, allowed, action):
    row = con.execute(
        "SELECT revision, approval FROM channel_playback_grant "
        "WHERE channel_id = ? AND work = ?",
        (channel_id, work),
    ).fetchone()
    existing = row[0] if row else None
    if existing != expected_grant:
        abort(409)
    if row is not None:
        _mark_waiting(con, [row[1]])
        con.execute(
            "DELETE FROM channel_playback_grant WHERE channel_id = ? AND work = ?",
            (channel_id, work),
        )
    if allowed:
        revision = uuid.uuid4().hex
        approval = 'channel-playback-' + revision
        action(
            con,
            approval,
            'publication',
            dict(work=work, channel=channel_id, access=channel_access),
        )
        con.execute(
            "INSERT INTO channel_playback_grant"
            "(channel_id, work, privacy_revision, revision, approval, access) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (channel_id, work, privacy_revision, revision, approval, channel_access),
        )


def clear(con, channel_id):
    rows = con.execute(
        "SELECT approval FROM channel_playback_grant WHERE channel_id = ?",
        (channel_id,),
    ).fetchall()
    _mark_waiting(con, [r[0] for r in rows])
    con.execute(
        "DELETE FROM channel_playback_grant WHERE channel_id = ?",
        (channel_id,),
    )
