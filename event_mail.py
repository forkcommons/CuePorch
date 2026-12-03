"""Operator-configured webinar notifications sent through the workspace TLS relay."""

import base64
from datetime import datetime, timezone
from html import escape
import json
from threading import Event, Thread
from time import time
from urllib.parse import urlencode
import uuid

from filelock import FileLock, Timeout
from flask import abort, request

from browser_account_security import private, secure_site
import event_player
import mail_relay
from registration_locale import LANGUAGES
from team_accounts import note
from team_branding import ACCENT, TYPES


SCHEMA = """
CREATE TABLE IF NOT EXISTS live_event_mail_setting(
 event TEXT PRIMARY KEY, revision TEXT NOT NULL, settings TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS live_event_mail_job(
 link TEXT NOT NULL, kind TEXT NOT NULL, offset INTEGER NOT NULL, due INTEGER NOT NULL,
 state TEXT NOT NULL DEFAULT 'queued', attempts INTEGER NOT NULL DEFAULT 0, PRIMARY KEY(link,kind,offset));
CREATE INDEX IF NOT EXISTS live_event_mail_due ON live_event_mail_job(state,due);
CREATE TABLE IF NOT EXISTS live_event_mail_language(
 link TEXT PRIMARY KEY REFERENCES live_attendance_link(id) ON DELETE CASCADE, language TEXT NOT NULL);
"""
DEFAULT = dict(confirmation=False, reminder_minutes=[], follow_up_hours=None)
RETRY_SECONDS = (15, 60, 300)
WATCHABLE = ("public", "password", "unlisted")
BRAND_FIELDS = {"from_name": 80, "footer": 1000}
DESIGN_FIELDS = (*BRAND_FIELDS, "messages", "accent", "logo_source")
LOGO_SOURCES = ("workspace", "event", "none")
MAIL_KINDS = ("confirmation", "reminder", "follow-up")
COPY_FIELDS = {"subject": 180, "body": 2000}


# Confirmation title, reminder title, follow-up title, join label and replay label.
MESSAGES = {
    "en": ("You're registered for {title}", "Reminder about {title}", "Thank you for registering for {title}",
           "Your personal join link", "Watch the replay"),
    "es": ("Te has registrado para {title}", "Recordatorio de {title}", "Gracias por registrarte para {title}",
           "Tu enlace personal de acceso", "Ver la repetición"),
    "fr": ("Votre inscription à {title} est confirmée", "Rappel pour {title}", "Merci de votre inscription à {title}",
           "Votre lien d'accès personnel", "Voir le replay"),
    "de": ("Deine Anmeldung für {title} ist bestätigt", "Erinnerung an {title}", "Vielen Dank für deine Anmeldung zu {title}",
           "Dein persönlicher Teilnahmelink", "Aufzeichnung ansehen"),
    "pt-BR": ("Sua inscrição para {title} foi confirmada", "Lembrete de {title}", "Obrigado por se inscrever para {title}",
              "Seu link pessoal de acesso", "Assistir à gravação"),
    "ko": ("{title} 등록이 완료되었습니다", "{title} 알림", "{title}에 등록해 주셔서 감사합니다",
           "개인 참여 링크", "다시 보기"),
    "ja": ("{title}への登録が完了しました", "{title}のリマインダー", "{title}にご登録いただきありがとうございます",
           "個人用参加リンク", "録画を見る"),
    "zh-Hans": ("您已注册参加{title}", "{title}提醒", "感谢您注册参加{title}",
                "您的专属加入链接", "观看回放"),
}


def remember_language(con, link, form):
    language = request.form.get("registration_language")
    if language not in ("en", *form.get("translations", {})):
        language = request.accept_languages.best_match(LANGUAGES) or "en"
    con.execute("INSERT OR IGNORE INTO live_event_mail_language(link,language) VALUES(?,?)", (link, language))


def settings(con, event):
    row = con.execute("SELECT revision,settings FROM live_event_mail_setting WHERE event=?", (event,)).fetchone()
    return (row["revision"], json.loads(row["settings"])) if row else (None, DEFAULT)


def copy_design(con, source, target):
    _, original = settings(con, source)
    design = {field: original[field] for field in DESIGN_FIELDS if field in original}
    if design:
        con.execute("INSERT INTO live_event_mail_setting VALUES(?,?,?)",
                    (target, uuid.uuid4().hex, json.dumps(DEFAULT | design)))


def enabled(config):
    return bool(config["confirmation"] or config["reminder_minutes"] or config["follow_up_hours"] is not None)


def text_settings(settings, limits):
    values = {}
    for field, limit in limits.items():
        if field not in settings:
            continue
        value = settings[field]
        allowed_breaks = "\n\r\t" if field in ("body", "footer") else ""
        if (not isinstance(value, str) or len(value) > limit
                or any(ord(ch) < 32 and ch not in allowed_breaks for ch in value)):
            abort(422, f"Use up to {limit} characters in {field.replace('_', ' ')} and avoid unsupported control characters.")
        values[field] = value.strip()
    return values


def validate_copy(value):
    if not isinstance(value, dict) or value.keys() - MESSAGES.keys():
        abort(422, "Choose a supported webinar email language.")
    messages = {}
    for language, variants in value.items():
        if not isinstance(variants, dict) or variants.keys() - set(MAIL_KINDS):
            abort(422, "Choose a supported webinar email type.")
        entries = {}
        for kind, fields in variants.items():
            if not isinstance(fields, dict) or fields.keys() - COPY_FIELDS.keys():
                abort(422, "Supply the webinar email subject or message.")
            custom = {key: text for key, text in text_settings(fields, COPY_FIELDS).items() if text}
            if custom:
                entries[kind] = custom
        if entries:
            messages[language] = entries
    return messages


def validate(config):
    if not isinstance(config, dict) or type(config.get("confirmation")) is not bool:
        abort(422, "Choose whether to send registration confirmations.")
    intervals = config.get("reminder_minutes")
    if (not isinstance(intervals, list) or len(intervals) > 10
            or any(type(offset) is not int or not 1 <= offset <= 90 * 1440 for offset in intervals)
            or len(set(intervals)) != len(intervals)):
        abort(422, "Use up to 10 distinct reminders from 1 minute to 90 days before the event.")
    follow_up = config.get("follow_up_hours")
    if follow_up is not None and (type(follow_up) is not int or not 0 <= follow_up <= 168):
        abort(422, "Set the follow-up delay to 0 through 168 hours, or leave it off.")
    result = dict(confirmation=config["confirmation"], reminder_minutes=sorted(intervals),
                  follow_up_hours=follow_up) | text_settings(config, BRAND_FIELDS)
    if "messages" in config:
        result["messages"] = validate_copy(config["messages"])
    if "accent" in config:
        accent = config["accent"]
        if not isinstance(accent, str) or (accent and not ACCENT.fullmatch(accent.lower())):
            abort(422, "Choose a six-digit email accent color.")
        result["accent"] = accent.lower()
    if "logo_source" in config:
        if config["logo_source"] not in LOGO_SOURCES:
            abort(422, "Choose a workspace logo, event logo, or no logo.")
        result["logo_source"] = config["logo_source"]
    return result


def visual_design(con, event, rules):
    workspace = con.execute("SELECT accent,logo FROM team_branding WHERE id=1").fetchone()
    accent = rules.get("accent") or (workspace["accent"] if workspace else None)
    source = rules.get("logo_source", "workspace")
    digest = event_player.settings(con, event)["logo"] if source == "event" else (
        workspace["logo"] if workspace and source == "workspace" else None)
    logo = None
    if digest:
        image = con.execute("SELECT mime,content FROM review_logo WHERE digest=?", (digest,)).fetchone()
        if image and image["mime"] in TYPES.values():
            logo = (image["mime"], image["content"])
    return accent, logo


def html_message(subject, content, link, accent, logo):
    style = f"border-top:6px solid {accent};padding-top:12px;" if accent else ""
    image = '<img src="cid:cueporch-logo" alt="Logo" width="160" style="max-width:100%;height:auto">' if logo else ""
    lines = (f'<a href="{escape(line)}">{escape(line)}</a>' if link and line == link else escape(line)
             for line in content.splitlines())
    body = "<br>\n".join(lines)
    return (f'<!doctype html><html><body><main style="{style}">{image}'
            f'<h1>{escape(subject)}</h1><p>{body}</p></main></body></html>')


def schedule(con, link, opens, expires, config, now, confirmation=False):
    planned = []
    if confirmation and config["confirmation"] and expires > now:
        planned.append(("confirmation", 0, now))
    planned.extend(("reminder", minutes, opens - 60 * minutes) for minutes in config["reminder_minutes"]
                   if opens - 60 * minutes >= now)
    follow_up = config["follow_up_hours"]
    if follow_up is not None and expires > now:
        planned.append(("follow-up", follow_up, expires + 3600 * follow_up))
    con.executemany("""INSERT INTO live_event_mail_job(link,kind,offset,due) VALUES(?,?,?,?)
                    ON CONFLICT(link,kind,offset) DO UPDATE SET state='queued',attempts=0,due=excluded.due
                    WHERE live_event_mail_job.state='canceled' AND excluded.kind<>'confirmation'""",
                    ((link, kind, offset, when) for kind, offset, when in planned))


def kind_enabled(config, kind, offset):
    if kind == "confirmation":
        return config["confirmation"]
    if kind == "reminder":
        return offset in config["reminder_minutes"]
    return config["follow_up_hours"] == offset


def message(origin, row, definition, signer, replay, unlisted_key, rules):
    title = " ".join(definition["title"].split())
    occurrence = datetime.fromtimestamp(row["opens"], timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    path = f"{origin}/events/{row['slug']}"
    confirmation, reminder, follow_up, join_label, replay_label = MESSAGES.get(row["language"], MESSAGES["en"])
    custom = rules.get("messages", {}).get(row["language"] or "en", {}).get(row["kind"], {})
    if row["kind"] == "follow-up":
        watch = urlencode({"occurrence": row["opens"], **({"key": unlisted_key} if unlisted_key else {})})
        link = f"{path}?{watch}" if replay else None
        replay_hint = f"\n\n{replay_label}\n{link}" if link else ""
        subject = follow_up.format(title=title)
        content = (custom.get("body") or subject + ".") + replay_hint
    else:
        subject = (confirmation if row["kind"] == "confirmation" else reminder).format(title=title)
        link = f"{path}/join#{signer.dumps(row['link'])}" if row["link"] else "[Personal link appears here]"
        lead = custom.get("body") or title
        content = f"{lead}\n{occurrence}\n\n{join_label}\n{link}"
    if rules.get("footer"):
        content += "\n\n" + rules["footer"]
    return custom.get("subject") or subject, content, rules.get("from_name"), link


def next_job(con, now):
    return con.execute("""SELECT j.*,l.event,l.opens,l.expires,CASE WHEN l.revoked=1 OR EXISTS(SELECT 1 FROM live_event_hubspot_member m WHERE m.link=l.id AND m.removed=1) THEN 1 ELSE 0 END AS revoked,l.event_revision,l.form_revision,r.email,
                       e.slug,e.revision AS current_revision,e.settings AS event_settings,e.publication,
                       f.revision AS current_form,o.delivery,a.status AS approval,x.link_key,g.language
                       FROM live_event_mail_job j JOIN live_attendance_link l ON l.id=j.link
                       LEFT JOIN live_event e ON e.id=l.event LEFT JOIN action a ON a.id=e.publication
                       LEFT JOIN viewer_form f ON f.kind='event' AND f.subject=l.event
                       LEFT JOIN viewer_registrant r ON r.kind='event' AND r.subject=l.event AND r.email_key=l.email_key
                       LEFT JOIN live_occurrence o ON o.event=l.event AND o.opens=l.opens
                       LEFT JOIN live_event_access x ON x.event=l.event
                       LEFT JOIN live_event_mail_language g ON g.link=l.id
                       WHERE j.state='queued' AND j.due<=? ORDER BY j.due,j.rowid LIMIT 1""", (now,)).fetchone()


def dispatch(con, row, now, origin, signer):
    _, rules = settings(con, row["event"])
    definition = json.loads(row["event_settings"] or "{}")
    late = (row["kind"] == "confirmation" and row["expires"] <= now
            or row["kind"] == "reminder" and row["opens"] <= now)
    eligible = (row["email"] and not row["revoked"] and not late
                and row["event_revision"] == row["current_revision"] and row["form_revision"] == row["current_form"]
                and definition.get("visibility") in WATCHABLE and row["delivery"] not in ("withdrawing", "withdrawn")
                and kind_enabled(rules, row["kind"], row["offset"]))
    if not eligible or row["approval"] not in ("eligible", "waiting"):
        return "canceled", None
    if row["approval"] == "waiting":
        return "waiting", None
    key = row["link_key"] if definition["visibility"] == "unlisted" else None
    subject, content, sender, link = message(origin, row, definition, signer, row["delivery"] == "replay", key, rules)
    accent, logo = visual_design(con, row["event"], rules)
    options = {"sender_name": sender} if sender else {}
    if accent or logo:
        options["html"] = html_message(subject, content, link, accent, logo)
        if logo:
            options["inline_logo"] = (logo[0].split("/", 1)[1], logo[1])
    return "ready", (subject, content, options)


def finish(con, row, state, due, attempts):
    con.execute("""UPDATE live_event_mail_job SET state=?,due=?,attempts=? WHERE link=? AND kind=? AND offset=?""",
                (state, due, attempts, row["link"], row["kind"], row["offset"]))


def start(app, tx, database, origin, signer):
    config = mail_relay.configured(origin)
    lease = str(database) + ".event-mail.lock"
    if not config:
        return lambda: None, lease
    stop = Event()

    def work():
        while not stop.is_set():
            try:
                with FileLock(lease, timeout=0):
                    now = int(time())
                    with tx() as con:
                        row = next_job(con, now)
                        if row:
                            state, mail = dispatch(con, row, now, origin, signer)
                            if state != "ready":
                                finish(con, row, "queued" if state == "waiting" else state, now + 15, row["attempts"])
                    if row and state == "ready":
                        subject, content, mail_options = mail
                        accepted = mail_relay.deliver(config, row["email"], subject, content, **mail_options)
                        attempts = row["attempts"] + 1
                        retry = not accepted and attempts <= len(RETRY_SECONDS)
                        due = int(time()) + RETRY_SECONDS[attempts - 1] if retry else row["due"]
                        with tx() as con:
                            finish(con, row, "accepted" if accepted else "queued" if retry else "failed", due, attempts)
                    if row:
                        continue
            except Timeout:
                pass
            except Exception:
                app.logger.exception("The webinar email queue could not be processed.")
            stop.wait(1)

    worker = Thread(target=work, name="CuePorch webinar email", daemon=True)
    worker.start()

    def close():
        stop.set()
        worker.join(8)

    return close, lease


def register(app, tx, database, origin, staff, read, signer):
    close, lease = start(app, tx, database, origin, signer)

    @app.post("/api/live-events/<uid>/registration/email/preview")
    def preview_event_mail(uid):
        secure_site(origin)
        staff()
        body = request.get_json()
        if not isinstance(body, dict) or body.get("language") not in tuple(MESSAGES) or body.get("kind") not in MAIL_KINDS:
            abort(422, "Choose a supported language and webinar email type.")
        draft = validate(body.get("settings"))
        with tx() as con:
            event, definition = read(con, uid)
            accent, logo = visual_design(con, uid, draft)
        example = dict(kind=body["kind"], language=body["language"], opens=int(time()), slug=event["slug"], link=None)
        subject, content, sender, _ = message(origin, example, definition, signer, False, None, draft)
        image = f"data:{logo[0]};base64,{base64.b64encode(logo[1]).decode('ascii')}" if logo else None
        return private(dict(subject=subject, body=content, sender=sender, accent=accent, logo=image))

    @app.route("/api/live-events/<uid>/registration/email", methods=["GET", "PUT"])
    def event_mail_settings(uid):
        secure_site(origin)
        actor = staff()
        ready = bool(mail_relay.configured(origin))
        if request.method == "PUT":
            body = request.get_json()
            if not isinstance(body, dict):
                abort(422, "Supply webinar email settings.")
            updated = validate(body.get("settings"))
            try:
                with FileLock(lease, timeout=10), tx() as con:
                    event, definition = read(con, uid)
                    revision, current = settings(con, uid)
                    if revision != body.get("revision"):
                        abort(409, "These email settings changed. Reload them before saving.")
                    if enabled(updated) and (not ready or definition["visibility"] not in WATCHABLE):
                        abort(409, "Use a configured secure mail relay and a separate event watch page.")
                    for field in DESIGN_FIELDS:
                        if field not in updated and field in current:
                            updated[field] = current[field]
                    if current != updated:
                        con.execute("""INSERT INTO live_event_mail_setting VALUES(?,?,?) ON CONFLICT(event) DO UPDATE
                                       SET revision=excluded.revision,settings=excluded.settings""",
                                    (uid, uuid.uuid4().hex, json.dumps(updated)))
                        now = int(time())
                        queued = con.execute("""SELECT j.link,j.kind,j.offset,j.attempts,j.due FROM live_event_mail_job j
                                                JOIN live_attendance_link l ON l.id=j.link
                                                WHERE l.event=? AND j.state='queued'""", (uid,)).fetchall()
                        for job in queued:
                            if not kind_enabled(updated, job["kind"], job["offset"]):
                                finish(con, job, "canceled", job["due"], job["attempts"])
                        links = con.execute("""SELECT id,opens,expires FROM live_attendance_link WHERE event=?
                                            AND event_revision=? AND revoked=0 AND expires>?""",
                                            (uid, event["revision"], now)).fetchall()
                        for link in links:
                            schedule(con, link["id"], link["opens"], link["expires"], updated, now)
                        note(con, actor, "live_event_email_changed", uid)
            except Timeout:
                abort(409, "A delivery is finishing. Reload email settings and try again.")
        with tx() as con:
            read(con, uid)
            revision, current = settings(con, uid)
            counts = con.execute("""SELECT j.state,COUNT(*) AS total FROM live_event_mail_job j JOIN live_attendance_link l
                                 ON l.id=j.link WHERE l.event=? GROUP BY j.state""", (uid,)).fetchall()
        return private(dict(ready=ready, revision=revision, settings=current,
                            deliveries={row["state"]: row["total"] for row in counts}))

    return close
