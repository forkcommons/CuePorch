"""Deliver one automatic reminder for invitations issued as email."""

from base64 import urlsafe_b64encode
import hmac
from threading import Event, Thread
from time import time

from browser_account_security import token_hash
import mail_relay


SCHEMA = """
CREATE TABLE IF NOT EXISTS team_invitation_reminder_policy(
    id INTEGER PRIMARY KEY CHECK (id=1), enabled INTEGER NOT NULL CHECK (enabled IN (0,1)));
"""
INTERVAL = 24 * 60 * 60
COOLDOWN = 60
SCAN_INTERVAL = 30


def initialize(con):
    columns = {row[1] for row in con.execute("PRAGMA table_info(team_invitation)")}
    for column, definition in (
        ("email_reminders", "INTEGER NOT NULL DEFAULT 0"),
        ("auto_reminder_attempted", "INTEGER NOT NULL DEFAULT 0"),
        ("reminder_attempted_at", "REAL"),
    ):
        if column not in columns:
            con.execute(f"ALTER TABLE team_invitation ADD COLUMN {column} {definition}")
    con.execute("""CREATE INDEX IF NOT EXISTS team_invitation_reminder_due
        ON team_invitation(expires) WHERE email_reminders=1 AND auto_reminder_attempted=0""")


def enabled(con):
    row = con.execute("SELECT enabled FROM team_invitation_reminder_policy WHERE id=1").fetchone()
    return bool(row and row["enabled"])


def set_enabled(con, value):
    con.execute("""INSERT INTO team_invitation_reminder_policy VALUES(1,?)
        ON CONFLICT(id) DO UPDATE SET enabled=excluded.enabled""", (value,))


def invitation_token(key, invitation_id):
    value = hmac.digest(key, invitation_id.encode("ascii"), "sha256")
    return urlsafe_b64encode(value).rstrip(b"=").decode("ascii")


def original_token(key, row):
    token = invitation_token(key, row["id"])
    return token if hmac.compare_digest(token_hash(token), row["token_hash"]) else None


def send(mail, origin, address, token):
    url = origin + "/team/join#" + token
    return mail_relay.deliver(
        mail, address, "Reminder: Your CuePorch team invitation",
        "Your invitation to join the CuePorch team is still pending:\n\n" + url +
        "\n\nThis is the original private link. It can be used once and keeps its original expiration.\n",
    )


def deliver_due(tx, mail, origin, key, invite_seconds):
    with tx() as con:
        if not enabled(con):
            return False
        now = time()
        row = con.execute("""SELECT id,email,token_hash FROM team_invitation
            WHERE email_reminders=1 AND auto_reminder_attempted=0
              AND expires>? AND expires<=?
              AND (reminder_attempted_at IS NULL OR reminder_attempted_at<=?)
            ORDER BY expires,id LIMIT 1""",
            (now, now + invite_seconds - INTERVAL, now - COOLDOWN)).fetchone()
        if not row:
            return False
        # Persist the claim before contacting SMTP. A restart cannot tell whether
        # the relay accepted an in-flight message, so it must not replay it.
        con.execute("""UPDATE team_invitation SET auto_reminder_attempted=1,reminder_attempted_at=?
            WHERE id=?""", (now, row["id"]))
    if token := original_token(key, row):
        send(mail, origin, row["email"], token)
    return True


def start(app, tx, mail, origin, key, invite_seconds):
    if not mail:
        return lambda: None
    stopping = Event()

    def worker():
        while not stopping.is_set():
            try:
                if deliver_due(tx, mail, origin, key, invite_seconds):
                    continue
            except Exception:
                app.logger.exception("CuePorch could not process automatic invitation reminders.")
            stopping.wait(SCAN_INTERVAL)

    thread = Thread(target=worker, name="CuePorch invitation reminders", daemon=True)
    thread.start()

    def stop():
        stopping.set()
        thread.join(timeout=10)

    return stop
