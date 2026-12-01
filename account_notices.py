"""Opt-in account notices from committed workspace events."""

from threading import Event, Thread
from time import time

from flask import abort, request

from browser_account_security import private, same_origin
from team_group_roles import EFFECTIVE_ROLE
import mail_relay


PATH = "notification-email"
LABELS = {
    "uploads": "Your video is ready in My Library",
    "public_activity": "There is new activity on one of your public videos",
    "live_limits": "The workspace reached its live input limit",
    "announcements": "A workspace announcement was released",
}
SUBJECTS = {
    "uploads": "Your CuePorch upload is ready",
    "public_activity": "New activity on your public CuePorch video",
    "live_limits": "CuePorch reached its live input limit",
    "announcements": "A new CuePorch workspace announcement",
}
SECURITY = {"team": "/team/security", "viewer": "/account/security"}
MANAGERS = ("owner", "admin")
CREATORS = (*MANAGERS, "contributor", "contributor_plus")
RETRY_SECONDS = (15 * 60, 30 * 60)
MAX_AGE = 2 * 86400
RETENTION = 30 * 86400
SCHEMA = """
CREATE TABLE IF NOT EXISTS account_notice_preference(
 scope TEXT NOT NULL, account TEXT NOT NULL, kind TEXT NOT NULL, address TEXT NOT NULL,
 PRIMARY KEY(scope,account,kind));
CREATE TABLE IF NOT EXISTS account_notice(
 scope TEXT NOT NULL, account TEXT NOT NULL, kind TEXT NOT NULL,
 event TEXT NOT NULL, resource TEXT NOT NULL, created REAL NOT NULL,
 state TEXT NOT NULL DEFAULT 'queued', attempts INTEGER NOT NULL DEFAULT 0, next_attempt REAL NOT NULL DEFAULT 0,
 PRIMARY KEY(scope,account,kind,event));
CREATE INDEX IF NOT EXISTS account_notice_dispatch ON account_notice(state,next_attempt,created);
CREATE INDEX IF NOT EXISTS account_notice_retention ON account_notice(created);
"""

# Keep moderation, scheduled approval changes and ordinary publication on the same event path.
COMMENT_TARGETS = """
INSERT OR IGNORE INTO account_notice(scope,account,kind,event,resource,created)
SELECT 'team', owner.member, 'public_activity', c.id, c.slug, (julianday('now')-2440587.5)*86400
FROM audience_comment c JOIN team_owned_work owner ON owner.work=c.slug
JOIN account_notice_preference p ON p.scope='team' AND p.account=owner.member AND p.kind='public_activity'
JOIN account_verified_email v ON v.scope=p.scope AND v.account=p.account AND v.address=p.address
WHERE c.kind='work'
"""
SCHEMA += f"""
CREATE TRIGGER IF NOT EXISTS notice_on_public_comment AFTER INSERT ON audience_comment
WHEN EXISTS(SELECT 1 FROM action WHERE id=NEW.approval AND status='eligible') BEGIN
 {COMMENT_TARGETS} AND c.id=NEW.id;
END;
CREATE TRIGGER IF NOT EXISTS notice_on_approved_comment AFTER UPDATE OF status ON action
WHEN OLD.status='waiting' AND NEW.status='eligible' AND NEW.step='public_comments' BEGIN
 {COMMENT_TARGETS} AND c.approval=NEW.id;
END;
CREATE TRIGGER IF NOT EXISTS notice_on_public_like AFTER INSERT ON audience_like
WHEN NEW.kind='work' BEGIN
 INSERT OR IGNORE INTO account_notice(scope,account,kind,event,resource,created)
 SELECT 'team', owner.member, 'public_activity', 'like:' || NEW.account || ':' || NEW.slug, NEW.slug, NEW.liked
 FROM team_owned_work owner
 JOIN account_notice_preference p ON p.scope='team' AND p.account=owner.member AND p.kind='public_activity'
 JOIN account_verified_email v ON v.scope=p.scope AND v.account=p.account AND v.address=p.address
 WHERE owner.work=NEW.slug;
END;
"""


def enqueue(con, kind, event, resource, *, member=None):
    # Membership and permission are checked again when the queued item is read.
    con.execute(f"""INSERT OR IGNORE INTO account_notice(scope,account,kind,event,resource,created)
        SELECT p.scope,p.account,p.kind,?,?,? FROM account_notice_preference p
        JOIN account_verified_email v ON v.scope=p.scope AND v.account=p.account AND v.address=p.address
        LEFT JOIN team_member m ON p.scope='team' AND m.id=p.account
        WHERE p.kind=? AND (? IS NULL OR (p.scope='team' AND p.account=?))
          AND (? <> 'live_limits' OR (m.removed IS NULL AND {EFFECTIVE_ROLE} IN ('owner','admin')))""",
                (event, resource, time(), kind, member, member, kind))


def cancel(con, scope, account, kind=None):
    if kind is None:
        con.execute("DELETE FROM account_notice_preference WHERE scope=? AND account=?", (scope, account))
        con.execute("DELETE FROM account_notice WHERE scope=? AND account=?", (scope, account))
        return
    values = (scope, account, kind)
    con.execute("DELETE FROM account_notice_preference WHERE scope=? AND account=? AND kind=?", values)
    con.execute("""UPDATE account_notice SET state='canceled' WHERE scope=? AND account=? AND kind=?
                   AND state IN ('queued','retry','claimed')""", values)


def eligible(role, kind):
    if kind == "live_limits":
        return role in MANAGERS
    return kind == "announcements" or role in CREATORS


def register_preferences(app, tx, scope, scheme, mutation, account_for, email):
    @app.route(f"/api/{scope}/{PATH}", methods=("GET", "PUT"), endpoint=scope + "_notification_email")
    def preference():
        secure = scheme()
        same_origin(secure)
        body = mutation(secure) if request.method == "PUT" else None
        with tx() as con:
            account = account_for(con, secure)
            uid, address = account["id"], account["email"]
            kinds = ("announcements",) if scope == "viewer" else tuple(LABELS)
            role = account["role"] if scope == "team" else None
            available = bool(email.config)
            verified = email.verified(con, account)
            if body is not None:
                switches = body.get("enabled")
                if not isinstance(switches, dict) or any(
                    kind not in kinds or type(enabled) is not bool for kind, enabled in switches.items()
                ):
                    abort(422, "Choose the available email preferences.")
                if any(enabled and not eligible(role, kind) for kind, enabled in switches.items()):
                    abort(403, "These notices require the matching workspace role.")
                if any(switches.values()) and not verified:
                    abort(409, "Verify your email address before subscribing.")
                if any(switches.values()) and not available:
                    abort(503, "The workspace has not configured account email.")
                for kind, enabled in switches.items():
                    if enabled:
                        con.execute("INSERT OR IGNORE INTO account_notice_preference VALUES(?,?,?,?)",
                                    (scope, uid, kind, address))
                    else:
                        cancel(con, scope, uid, kind)
            enabled = {row[0] for row in con.execute(
                "SELECT kind FROM account_notice_preference WHERE scope=? AND account=? AND address=?",
                (scope, uid, address),
            )}
        return private(dict(available=available, verified=verified, preferences={
            kind: dict(enabled=kind in enabled, eligible=eligible(role, kind)) for kind in kinds
        }))


def visible(con, item, public_listing):
    kind, resource = item["kind"], item["resource"]
    if not eligible(item["role"], kind):
        return False
    if kind in ("uploads", "public_activity"):
        if not con.execute("""SELECT 1 FROM team_owned_work WHERE work=? AND member=?
                AND NOT EXISTS(SELECT 1 FROM library_deleted_item WHERE kind='work' AND item=team_owned_work.work)
                AND NOT EXISTS(SELECT 1 FROM case_hold WHERE active=1 AND work=team_owned_work.work)""",
                           (resource, item["account"])).fetchone():
            return False
        if kind == "uploads":
            return True
        if ("work", resource) not in public_listing(con, ("work", resource)):
            return False
        if item["event"].startswith("like:"):
            actor = item["event"].split(":", 2)[1]
            return bool(con.execute("SELECT 1 FROM audience_like WHERE kind='work' AND account=? AND slug=?",
                                    (actor, resource)).fetchone())
        from library_details import public_comments_allowed
        return bool(con.execute("""SELECT 1 FROM audience_comment c JOIN action a ON a.id=c.approval
            WHERE c.id=? AND c.slug=? AND a.status='eligible'""", (item["event"], resource)).fetchone()
                    and public_comments_allowed(con, resource))
    if kind == "live_limits":
        return bool(con.execute("SELECT 1 FROM live_event WHERE id=?", (resource,)).fetchone())
    return bool(con.execute("SELECT 1 FROM workspace_update WHERE slug=? AND state='released'", (resource,)).fetchone())


def deliver_due(tx, mail, origin, public_listing, *, now=None):
    now = time() if now is None else now
    with tx() as con:
        con.execute("DELETE FROM account_notice WHERE created<?", (now - RETENTION,))
        item = con.execute(f"""SELECT n.*,p.address,{EFFECTIVE_ROLE} AS role
            FROM account_notice n
            JOIN account_notice_preference p USING(scope,account,kind)
            JOIN account_verified_email v ON v.scope=n.scope AND v.account=n.account AND v.address=p.address
            LEFT JOIN team_member m ON n.scope='team' AND m.id=n.account AND m.removed IS NULL
            LEFT JOIN audience_account a ON n.scope='viewer' AND a.id=n.account
            WHERE (m.email=p.address OR a.email=p.address) AND n.created>=?
              AND n.state IN ('queued','retry') AND n.next_attempt<=?
            ORDER BY n.created,n.scope,n.account,n.event LIMIT 1""", (now - MAX_AGE, now)).fetchone()
        if item is None:
            return False
        identity = tuple(item[key] for key in ("scope", "account", "kind", "event"))
        where = "scope=? AND account=? AND kind=? AND event=?"
        if not visible(con, item, public_listing):
            con.execute(f"UPDATE account_notice SET state='canceled' WHERE {where}", identity)
            return True
        # Commit the durable claim before SMTP. An ambiguous send is never repeated.
        con.execute(f"UPDATE account_notice SET state='claimed',attempts=attempts+1 WHERE {where}", identity)
    kind, attempts = item["kind"], item["attempts"]
    link = {"uploads": "/team", "public_activity": "/team", "live_limits": "/operator/live-events",
            "announcements": "/whats-new/" + item["resource"]}[kind]
    preferences = SECURITY[item["scope"]] + "#notification-email"
    text = f"{LABELS[kind]}.\n\nOpen CuePorch: {origin}{link}\nManage email preferences: {origin}{preferences}\n"
    result = mail_relay.delivery_outcome(mail, item["address"], SUBJECTS[kind], text)
    retry = result == "temporary" and attempts < len(RETRY_SECONDS)
    with tx() as con:
        con.execute(f"UPDATE account_notice SET state=?,next_attempt=? WHERE {where} AND state='claimed'",
                    ("retry" if retry else result, now + RETRY_SECONDS[attempts] if retry else 0, *identity))
    return True


def start(app, tx, origin, public_listing):
    mail = mail_relay.configured(origin)
    if mail is None:
        return lambda: None
    stopping = Event()

    def worker():
        while not stopping.is_set():
            try:
                if deliver_due(tx, mail, origin, public_listing):
                    continue
            except Exception:
                app.logger.exception("CuePorch could not process an account notice.")
            stopping.wait(30)

    thread = Thread(target=worker, name="CuePorch account notices", daemon=True)
    thread.start()

    def stop():
        stopping.set()
        thread.join(timeout=10)

    return stop
