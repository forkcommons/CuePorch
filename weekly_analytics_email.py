"""Opt-in aggregate viewing summaries for verified workspace administrators."""

from datetime import datetime, time as midnight, timedelta, timezone
from threading import Event, Thread
from time import time

from flask import abort, request

import analytics_reports
from browser_account_security import private, same_origin
import mail_relay
from team_group_roles import EFFECTIVE_ROLE


SCHEMA = """
CREATE TABLE IF NOT EXISTS weekly_analytics_subscription(
 member TEXT PRIMARY KEY, address TEXT NOT NULL, enabled_at REAL NOT NULL);
CREATE TABLE IF NOT EXISTS weekly_analytics_delivery(
 member TEXT NOT NULL, week TEXT NOT NULL, address TEXT NOT NULL,
 attempts INTEGER NOT NULL, state TEXT NOT NULL, next_attempt REAL NOT NULL,
 PRIMARY KEY(member,week));
"""
RETRY_SECONDS = (15 * 60, 30 * 60)
SCAN_SECONDS = 60
SUBJECT = "Your weekly CuePorch analytics"
PATH = "weekly-analytics"


def previous_week(now):
    today = datetime.fromtimestamp(now, timezone.utc).date()
    boundary = today - timedelta(days=today.weekday())
    return boundary - timedelta(days=7), boundary - timedelta(days=1), datetime.combine(
        boundary, midnight.min, timezone.utc,
    ).timestamp()


def deliver_due(tx, mail, origin, read_works, managers, *, now=None):
    now = time() if now is None else now
    first, last, cutoff = previous_week(now)
    week = first.isoformat()
    with tx() as con:
        recipient = con.execute(f"""SELECT m.id,m.email,coalesce(d.attempts,0) AS attempts
            FROM weekly_analytics_subscription s JOIN team_member m ON m.id=s.member
            JOIN account_verified_email v ON v.scope='team' AND v.account=m.id AND v.address=m.email
            LEFT JOIN weekly_analytics_delivery d ON d.member=m.id AND d.week=?
            WHERE m.removed IS NULL AND s.address=m.email AND s.enabled_at<?
              AND {EFFECTIVE_ROLE} IN ({','.join('?' for _ in managers)})
              AND (d.member IS NULL OR (d.address=m.email AND d.state='retry' AND d.next_attempt<=?))
            ORDER BY s.enabled_at,m.id LIMIT 1""", (week, cutoff, *managers, now)).fetchone()
        if not recipient:
            return False
        member, address, attempts = recipient
        totals = analytics_reports.workspace_summary(con, read_works(), {"from": week, "to": last.isoformat()})["totals"]
        # A crash after SMTP accepts a message leaves the claim closed. Only an
        # explicit temporary rejection permits another attempt for this week.
        con.execute("""INSERT INTO weekly_analytics_delivery VALUES(?,?,?,?,'claimed',0)
                    ON CONFLICT(member,week) DO UPDATE SET attempts=excluded.attempts,state='claimed',next_attempt=0""",
                    (member, week, address, attempts + 1))

    text = (f"Workspace viewing activity for {first.isoformat()} through {last.isoformat()} (UTC).\n\n"
            f"Impressions: {totals['impressions']}\nViews: {totals['views']}\n"
            f"Completed views: {totals['finishes']}\nSeconds watched: {totals['watched_seconds']:g}\n\n"
            f"Manage this preference after signing in:\n{origin}/team/security#{PATH}\n")
    result = mail_relay.delivery_outcome(mail, address, SUBJECT, text)
    retry = result == "temporary" and attempts < len(RETRY_SECONDS)
    with tx() as con:
        con.execute("""UPDATE weekly_analytics_delivery SET state=?,next_attempt=?
                    WHERE member=? AND week=? AND state='claimed'""",
                    ("retry" if retry else result, now + RETRY_SECONDS[attempts] if retry else 0, member, week))
    return True


def register(app, tx, origin, scheme, mutation, account_for, email, read_works, managers):
    @app.route("/api/team/" + PATH, methods=("GET", "PUT"))
    def weekly_analytics_preference():
        secure = scheme()
        same_origin(secure)
        with tx() as con:
            account = account_for(con, secure)
            eligible = account["role"] in managers
            verified = email.verified(con, account)
            available = bool(email.config)
            uid, address = account["id"], account["email"]
            if request.method == "PUT":
                enabled = mutation(secure).get("enabled")
                if type(enabled) is not bool:
                    abort(422, "Choose whether to receive weekly analytics email.")
                if not enabled:
                    con.execute("DELETE FROM weekly_analytics_subscription WHERE member=?", (uid,))
                else:
                    if not eligible:
                        abort(403, "Weekly analytics requires workspace report access.")
                    if not verified:
                        abort(409, "Verify your account email before subscribing.")
                    if not available:
                        abort(503, "The workspace has not configured account email delivery.")
                    con.execute("""INSERT INTO weekly_analytics_subscription VALUES(?,?,?)
                                   ON CONFLICT(member) DO UPDATE SET address=excluded.address,enabled_at=excluded.enabled_at
                                   WHERE address<>excluded.address""", (uid, address, time()))
            saved = con.execute("SELECT address FROM weekly_analytics_subscription WHERE member=?", (uid,)).fetchone()
        return private(dict(eligible=eligible, verified=verified, available=available,
                            enabled=bool(saved and saved["address"] == address)))

    return start(app, tx, email.config, origin, read_works, managers)


def start(app, tx, mail, origin, read_works, managers):
    if not mail:
        return lambda: None
    stopping = Event()

    def worker():
        while not stopping.is_set():
            try:
                if deliver_due(tx, mail, origin, read_works, managers):
                    continue
            except Exception:
                app.logger.exception("CuePorch could not process a weekly analytics email.")
            stopping.wait(SCAN_SECONDS)

    thread = Thread(target=worker, name="CuePorch weekly analytics email", daemon=True)
    thread.start()

    def stop():
        stopping.set()
        thread.join(timeout=10)

    return stop
