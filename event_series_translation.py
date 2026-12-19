"""Generate Event Series translations with the configured local TextFlowKit runtime."""

import json
import logging
import time
import uuid

from flask import abort, request
from werkzeug.exceptions import HTTPException

import ai_usage
import caption_adapter
import event_landing_translation
import event_series_locale
import local_model
import registration_locale
import team_ai_policy
from browser_account_security import private
from library_interactivity import text_field

LIMITS = {"title": 128, "description": 5000, "date_label": 100, "timezone_label": 100}


SCHEMA = """
CREATE TABLE IF NOT EXISTS live_series_translation (
    id        TEXT PRIMARY KEY,
    series    TEXT NOT NULL,
    revision  TEXT NOT NULL,
    language  TEXT NOT NULL,
    member    TEXT,
    apply_now INTEGER NOT NULL DEFAULT 1,
    state     TEXT NOT NULL,
    result    TEXT,
    error     TEXT,
    created   REAL NOT NULL,
    UNIQUE (series, revision, language)
);
"""


def public_job(row):
    state = (
        "waiting"
        if row["state"] == "queued" and row["gate"] == "waiting"
        else row["state"]
    )
    result = json.loads(row["result"]) if row["result"] else None
    return {
        "id": row["id"],
        "language": row["language"],
        "revision": row["revision"],
        "state": state,
        "apply_now": bool(row["apply_now"]),
        "result": result,
        "error": row["error"],
    }


def update_job(con, job, state, result=None, error=None):
    if result is not None:
        result = json.dumps(result)
    con.execute(
        "UPDATE live_series_translation SET state=?, result=?, error=? WHERE id=?",
        (state, result, error, job['id']),
    )


def feature_for(series):
    if series.startswith("form:"):
        return "form_localization"
    if series.startswith("event:"):
        return "event_landing_translation"
    return "event_series_translation"


def identifiers(series):
    if series.startswith("form:"):
        _, kind, uid = series.split(":", 2)
        return (uid if kind == "video" else None), (uid if kind == "event" else None)
    return None, series.removeprefix("event:")


def form_metadata(series):
    if not series.startswith("form:"):
        return None
    _, kind, uid = series.split(":", 2)
    metadata = {"form": kind, "form_id": uid}
    if kind == "showcase":
        metadata["showcase"] = uid
    return metadata


def ledger(con, job, state, error=None, *, backend=None, backend_kind=None, started=None,
           prior_duration=0.0, duration_seconds=None, tokens=0, ended=None):
    feature = feature_for(job["series"])
    existing = con.execute(
        "SELECT backend_provider,backend_model,backend_kind FROM ai_usage_ledger "
        "WHERE job_id=? AND feature=?",
        (job["id"], feature),
    ).fetchone()
    if backend is None:
        if existing and (existing["backend_provider"] or existing["backend_model"]):
            backend = (existing["backend_provider"], existing["backend_model"])
        else:
            backend = ai_usage.translation_backend(feature)
    provider, model = ai_usage.normalize_backend(backend)
    if backend_kind is None:
        if (existing and existing["backend_kind"] in ("local", "cloud")
                and existing["backend_provider"] == provider
                and existing["backend_model"] == model):
            backend_kind = existing["backend_kind"]
        else:
            backend_kind = ai_usage.backend_kind(provider, model, feature=feature)
    else:
        backend_kind = str(backend_kind).strip().casefold()
        if backend_kind not in ("local", "cloud"):
            backend_kind = ai_usage.backend_kind(provider, model, feature=feature)
    work, event = identifiers(job["series"])
    member = job["member"]
    actor = ("team:" + member) if member else "operator"
    now = time.time() if ended is None else ended
    if started is None:
        started_at = now
        duration = (max(0.0, float(duration_seconds)) if duration_seconds is not None
                    else max(0.0, float(prior_duration)))
    else:
        started_at = started
        duration = (max(0.0, float(duration_seconds)) if duration_seconds is not None
                    else max(0.0, float(prior_duration)) + max(0.0, now - started))
    metadata = {"queued_at": job["created"]} if job["created"] is not None else {}
    form = form_metadata(job["series"])
    if form:
        metadata.update(form)
    ai_usage.record(con, job["id"], feature, (provider, model), status=state, error=error,
                    backend_kind=backend_kind,
                    started_at=started_at, ended_at=now, duration_seconds=duration,
                    audio_seconds=0, tokens=tokens, work=work, event=event,
                    language=job["language"], actor=actor, member_id=member,
                    metadata=metadata or None)


def checked_series(con, job, *, backend=None, backend_kind=None, started=None,
                   prior_duration=0.0, tokens=0):
    reason = team_ai_policy.restriction(con, 'translation', job['member'])
    if reason:
        update_job(con, job, 'blocked', error=reason)
        ledger(con, job, 'blocked', reason, backend=backend, backend_kind=backend_kind,
               started=started, prior_duration=prior_duration, tokens=tokens)
        return None
    page = con.execute(
        "SELECT * FROM live_series_page WHERE id=? AND revision=?",
        (job['series'], job['revision']),
    ).fetchone()
    if page is None:
        update_job(con, job, 'superseded', error='series revision is not current')
        con.execute("""UPDATE action SET status='rejected',decision='superseded'
            WHERE id=? AND status IN ('waiting','eligible')""", (job["id"],))
        ledger(con, job, 'superseded', 'series revision is not current',
               backend=backend, backend_kind=backend_kind, started=started,
               prior_duration=prior_duration, tokens=tokens)
        return None
    return page


def translation_fields(settings, language, stopping):
    presentation = settings.get('presentation', {})
    source = dict(
        title=settings['title'],
        description=settings['description'],
        date_label=presentation.get('date_label', ''),
        timezone_label=presentation.get('timezone_label', ''),
    )
    result = dict(published=False, **dict.fromkeys(source, ''))
    records = [(None, key, text, LIMITS[key]) for key, text in source.items() if text]
    for group, (collection_key, field, limit) in event_series_locale.CONTENT_FIELDS.items():
        records.extend(
            (group, field, text, limit)
            for text in dict.fromkeys(item[field] for item in presentation.get(collection_key, []))
        )
    items = caption_adapter.translate_cues(
        [dict(text=text) for _, _, text, _ in records], language, stopping
    )
    content_entries = {}
    for (group, key, source_text, limit), item in zip(records, items, strict=True):
        if not isinstance(item, dict) or not isinstance(item.get('text'), str) or not item['text'].strip():
            raise caption_adapter.CaptionError('The translation was incomplete.')
        text = text_field(item['text'], 'a translated ' + key, limit, required=True)
        if group is None:
            result[key] = text
        else:
            content_entries.setdefault(group, []).append(dict(source=source_text, text=text))
    if content_entries:
        result['content'] = content_entries
    return result


def checked_landing(con, job, *, backend=None, backend_kind=None, started=None,
                    prior_duration=0.0, tokens=0):
    reason = team_ai_policy.restriction(con, 'translation', job['member'])
    if reason:
        update_job(con, job, 'blocked', error=reason)
        ledger(con, job, 'blocked', reason, backend=backend, backend_kind=backend_kind,
               started=started, prior_duration=prior_duration, tokens=tokens)
        return None
    source = event_landing_translation.read_source(
        con, job['series'].removeprefix('event:')
    )
    if source is None or source['revision'] != job['revision']:
        update_job(con, job, 'superseded', error='landing source changed')
        con.execute("""UPDATE action SET status='rejected',decision='superseded'
            WHERE id=? AND status IN ('waiting','eligible')""", (job["id"],))
        ledger(con, job, 'superseded', 'landing source changed',
               backend=backend, backend_kind=backend_kind, started=started,
               prior_duration=prior_duration, tokens=tokens)
        return None
    return source


def checked_form(con, job, *, backend=None, backend_kind=None, started=None,
                 prior_duration=0.0, tokens=0):
    reason = team_ai_policy.restriction(con, "form_localization", job["member"])
    if reason:
        update_job(con, job, "blocked", error=reason)
        ledger(con, job, "blocked", reason, backend=backend, backend_kind=backend_kind,
               started=started, prior_duration=prior_duration, tokens=tokens)
        return None
    _, kind, uid = job["series"].split(":", 2)
    source = registration_locale.translation_source(con, kind, uid)
    if source is None or source["revision"] != job["revision"]:
        update_job(con, job, "superseded", error="Registration form changed.")
        con.execute("""UPDATE action SET status='rejected',decision='superseded'
            WHERE id=? AND status IN ('waiting','eligible')""", (job["id"],))
        ledger(con, job, "superseded", "Registration form changed.",
               backend=backend, backend_kind=backend_kind, started=started,
               prior_duration=prior_duration, tokens=tokens)
        return None
    return source


def supersede_stale_landing(con, rows, current_revision):
    stale = [item for item in rows
             if item["revision"] != current_revision and item["state"] == "draft"]
    for item in stale:
        update_job(con, item, "superseded", error="landing source changed")
        con.execute("""UPDATE action SET status='rejected',decision='superseded'
            WHERE id=? AND status IN ('waiting','eligible')""", (item["id"],))
        ledger(con, item, "superseded", "landing source changed")
    return bool(stale)


def process(tx, save_translation, stopping):
    with tx() as con:
        job = con.execute(
            """SELECT j.*, a.status AS gate FROM live_series_translation j
               JOIN action a ON a.id=j.id WHERE j.state IN ('queued','running')
               AND a.status IN ('eligible','rejected') ORDER BY j.created LIMIT 1"""
        ).fetchone()
        if job is None:
            return
        feature = feature_for(job['series'])
        existing = con.execute(
            "SELECT status,duration_seconds,backend_provider,backend_model,backend_kind "
            "FROM ai_usage_ledger WHERE job_id=? AND feature=?",
            (job["id"], feature),
        ).fetchone()
        prior_duration = 0.0
        if existing and existing["status"] in ai_usage.PENDING_STATUSES:
            prior_duration = max(0.0, float(existing["duration_seconds"] or 0.0))
        backend = None
        backend_kind = None
        if existing and (existing["backend_provider"] or existing["backend_model"]):
            backend = (existing["backend_provider"], existing["backend_model"])
            if existing["backend_kind"] in ("local", "cloud"):
                backend_kind = existing["backend_kind"]
        if backend is None:
            backend = ai_usage.translation_backend(feature)
        if backend_kind is None:
            backend_kind = ai_usage.backend_kind(
                *ai_usage.normalize_backend(backend), feature=feature)
        if job['gate'] == 'rejected':
            update_job(con, job, 'rejected')
            ledger(con, job, 'rejected', 'The request was rejected before generation.',
                   backend=backend, backend_kind=backend_kind, prior_duration=prior_duration)
            return
        is_landing = job['series'].startswith('event:')
        checker = checked_landing if is_landing else checked_series
        is_form = job["series"].startswith("form:")
        if is_form:
            checker = checked_form
        source = checker(con, job, backend=backend, backend_kind=backend_kind,
                         prior_duration=prior_duration)
        if source is None:
            return
        started = time.time()
        update_job(con, job, 'running')
        ledger(con, job, 'running', backend=backend, backend_kind=backend_kind,
               started=started, ended=started, duration_seconds=prior_duration)
    source_payload = None
    tokens = 0

    def requeue():
        with local_model.worker_finalize():
            with tx() as con:
                changed = con.execute(
                    "UPDATE live_series_translation SET state='queued',error=NULL "
                    "WHERE id=? AND state='running'",
                    (job["id"],),
                ).rowcount
                if changed:
                    ended = time.time()
                    ledger(con, job, 'queued', error=None, backend=backend,
                           backend_kind=backend_kind, started=started, ended=ended,
                           prior_duration=prior_duration, tokens=tokens)

    if stopping.is_set():
        requeue()
        return
    try:
        if is_form:
            source_payload = source["settings"]
            settings = source["settings"]
            translated = registration_locale.generate_translation(source["settings"], job["language"], stopping)
        elif is_landing:
            source_payload = source
            translated = event_landing_translation.translation_fields(
                source, job['language'], stopping
            )
        else:
            settings = json.loads(source['settings'])
            source_payload = settings
            translated = translation_fields(settings, job['language'], stopping)
        tokens = ai_usage.estimate_tokens(source_payload, translated)
    except (HTTPException, OSError, ValueError):
        if stopping.is_set():
            requeue()
        else:
            with tx() as con:
                update_job(con, job, 'failed', error='Translation could not be generated.')
                ledger(con, job, 'failed', 'Translation could not be generated.',
                       backend=backend, backend_kind=backend_kind, started=started,
                       prior_duration=prior_duration,
                       tokens=ai_usage.estimate_tokens(source_payload) if source_payload is not None else 0)
        return
    except Exception:
        logging.getLogger(__name__).exception("Translation job %s failed unexpectedly", job["id"])
        if stopping.is_set():
            requeue()
        else:
            with tx() as con:
                update_job(con, job, 'failed', error='Translation could not be generated.')
                ledger(con, job, 'failed', 'Translation could not be generated.',
                       backend=backend, backend_kind=backend_kind, started=started,
                       prior_duration=prior_duration,
                       tokens=ai_usage.estimate_tokens(source_payload) if source_payload is not None else 0)
        return

    if stopping.is_set():
        requeue()
        return

    try:
        with tx() as con:
            source = checker(con, job, backend=backend, backend_kind=backend_kind,
                             started=started, prior_duration=prior_duration, tokens=tokens)
            if not source:
                return
            if job['apply_now']:
                if is_landing:
                    event_landing_translation.save_translation(
                        con, source, job['language'], translated
                    )
                else:
                    save_translation(con, source, settings, job['language'], translated)
                update_job(con, job, 'saved')
            else:
                update_job(con, job, 'draft', result=translated)
            record_state = 'saved' if job['apply_now'] else 'draft'
            ended = time.time()
            ledger(con, job, record_state, backend=backend, backend_kind=backend_kind,
                   started=started, prior_duration=prior_duration, tokens=tokens, ended=ended)
    except local_model.WorkerInactive:
        requeue()
        return
    except Exception:
        logging.getLogger(__name__).exception("Translation job %s could not finish", job["id"])
        if stopping.is_set():
            requeue()
        else:
            with tx() as con:
                update_job(con, job, 'failed', error='Translation could not be saved.')
                ledger(con, job, 'failed', 'Translation could not be saved.', backend=backend,
                       backend_kind=backend_kind, started=started,
                       prior_duration=prior_duration, tokens=tokens)


def register(app, tx, ai_actor, action):
    @app.route("/api/library/work/<uid>/registration/translation", methods=["GET", "POST"], defaults={"kind": "video"})
    @app.route("/api/showcases/<uid>/registration/translation", methods=["GET", "POST"], defaults={"kind": "showcase"})
    @app.route("/api/live-events/<uid>/registration/translation", methods=["GET", "POST"], defaults={"kind": "event"})
    def translate_registration(uid, kind):
        request.max_content_length = 4096
        body = request.args if request.method == "GET" else request.get_json(silent=True)
        with tx() as con:
            _, member = ai_actor(con)
            if not isinstance(body, dict):
                abort(400)
            denial = team_ai_policy.restriction(con, "form_localization", member, check_capacity=False)
            if denial:
                abort(403, denial)
            source = registration_locale.translation_source(con, kind, uid)
            if not source or body.get("revision") != source["revision"]:
                abort(409, "Save the current form before translating it.")
            language = body.get("language")
            if not isinstance(language, str) or language == "en" or language not in registration_locale.LANGUAGES:
                abort(422, "Choose a supported target language.")
            scope = f"form:{kind}:{uid}"
            def lookup():
                return con.execute("""SELECT t.*, a.status AS gate FROM live_series_translation t
                    JOIN action a ON a.id=t.id WHERE t.series=? AND t.revision=? AND t.language=?""",
                    (scope, source["revision"], language)).fetchone()
            job = lookup()
            if request.method == "GET":
                if job is None or job["id"] != body.get("job"):
                    abort(404)
                limits = ai_usage.soft_limit_status(con, team_ai_policy.load(con)[1])
                return private(dict(public_job(job), soft_limits=limits, warnings=limits["warnings"]))
            if job is None:
                denial = team_ai_policy.restriction(con, "form_localization", member)
                if denial:
                    abort(403, denial)
                if not caption_adapter.translation_runtime():
                    abort(409, "Configure TextFlowKit and a local translation model first.")
                job_id = uuid.uuid4().hex
                action(con, job_id, "translation", {"form": kind, "title": source["settings"]["heading"],
                                                    "language": language})
                con.execute("""INSERT INTO live_series_translation
                    (id,series,revision,language,member,apply_now,state,created) VALUES(?,?,?,?,?,0,'queued',?)""",
                    (job_id, scope, source["revision"], language, member, time.time()))
                job = lookup()
            limits = ai_usage.soft_limit_status(con, team_ai_policy.load(con)[1])
            return private(dict(public_job(job), soft_limits=limits, warnings=limits["warnings"]),
                           200 if job["state"] == "draft" else 202)

    @app.route('/api/event-series/<uid>/translation-jobs', methods=['GET', 'POST'])
    @app.route('/api/live-events/<uid>/landing/translation-jobs',
               methods=['GET', 'POST'], defaults={'landing': True})
    def event_series_translation_jobs(uid, landing=False):
        with tx() as con:
            _, member = ai_actor(con)
            scope = 'event:' + uid if landing else uid
            if landing:
                row = event_landing_translation.read_source(con, uid)
            else:
                row = con.execute('SELECT * FROM live_series_page WHERE id=?', (uid,)).fetchone()
            if row is None:
                abort(404)
            expected_revision = row['landing_revision'] if landing else row['revision']

            def serialize(item):
                job = public_job(item)
                if landing:
                    current = item['revision'] == row['revision']
                    job['revision'] = expected_revision if current else None
                return job

            history_query = (
                "SELECT t.*, a.status AS gate FROM live_series_translation t "
                "JOIN action a ON a.id = t.id "
                "WHERE t.series=? "
                "ORDER BY t.created DESC LIMIT 10"
            )
            if request.method in ("GET", "HEAD"):
                if landing:
                    supersede_stale_landing(
                        con,
                        con.execute(
                            "SELECT t.*, a.status AS gate FROM live_series_translation t "
                            "JOIN action a ON a.id = t.id "
                            "WHERE t.series=? AND t.revision<>? AND t.state='draft'",
                            (scope, row['revision']),
                        ).fetchall(),
                        row['revision'],
                    )
                rows = con.execute(history_query, (scope,)).fetchall()
                limits = ai_usage.soft_limit_status(con, team_ai_policy.load(con)[1])
                return private(dict(
                    jobs=[serialize(item) for item in rows],
                    available=bool(caption_adapter.translation_runtime()) and not team_ai_policy.restriction(
                        con, "translation", member
                    ),
                    soft_limits=limits, warnings=limits["warnings"],
                ))

            request.max_content_length = 4096
            body = request.get_json(silent=True)
            if not isinstance(body, dict):
                abort(400)

            if body.get('revision') != expected_revision:
                abort(409)

            settings = row['settings'] if landing else json.loads(row['settings'])
            loc = settings.get('localization', event_series_locale.DEFAULTS)
            base = loc['base']

            language = body.get('language')
            if not isinstance(language, str) or language not in event_series_locale.LANGUAGES:
                abort(400)
            if language == base:
                abort(400)

            apply_now = body.get('apply_now', True)
            if not isinstance(apply_now, bool):
                abort(400)

            denial = team_ai_policy.restriction(con, 'translation', member)
            if denial:
                abort(403, description=denial)

            if not caption_adapter.translation_runtime():
                abort(409, "Configure TextFlowKit and a local translation model first.")

            existing = con.execute(
                "SELECT t.*, a.status AS gate FROM live_series_translation t "
                "JOIN action a ON a.id = t.id "
                "WHERE t.series=? AND t.revision=? AND t.language=?",
                (scope, row['revision'], language),
            ).fetchone()
            if existing is not None:
                if landing and supersede_stale_landing(
                    con, con.execute(
                        "SELECT t.*, a.status AS gate FROM live_series_translation t "
                        "JOIN action a ON a.id = t.id "
                        "WHERE t.series=? AND t.revision<>? AND t.state='draft'",
                        (scope, row['revision']),
                    ).fetchall(), row['revision']
                ):
                    existing = con.execute(
                        "SELECT t.*, a.status AS gate FROM live_series_translation t "
                        "JOIN action a ON a.id = t.id WHERE t.id=?",
                        (existing['id'],),
                    ).fetchone()
                limits = ai_usage.soft_limit_status(con, team_ai_policy.load(con)[1])
                return private(dict(job=serialize(existing), soft_limits=limits, warnings=limits["warnings"]), 202)

            job_id = uuid.uuid4().hex
            identity = {'event': uid} if landing else {'series': uid}
            title = row['title'] if landing else settings['title']
            action(con, job_id, 'translation', dict(title=title, language=language) | identity)
            con.execute(
                "INSERT INTO live_series_translation "
                "(id, series, revision, language, member, apply_now, state, created) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    job_id,
                    scope,
                    row['revision'],
                    language,
                    member,
                    apply_now,
                    'queued',
                    time.time(),
                ),
            )
            new_row = con.execute(
                "SELECT t.*, a.status AS gate FROM live_series_translation t "
                "JOIN action a ON a.id = t.id "
                "WHERE t.id=?",
                (job_id,),
            ).fetchone()
            if landing:
                supersede_stale_landing(
                    con,
                    con.execute(
                        "SELECT t.*, a.status AS gate FROM live_series_translation t "
                        "JOIN action a ON a.id = t.id "
                        "WHERE t.series=? AND t.revision<>? AND t.state='draft'",
                        (scope, row['revision']),
                    ).fetchall(),
                    row['revision'],
                )
            limits = ai_usage.soft_limit_status(con, team_ai_policy.load(con)[1])
            return private(dict(job=serialize(new_row), soft_limits=limits, warnings=limits["warnings"]), 202)


def start(app, root, tx, save_translation):
    lock_path = root / ".event-series-translation.lock"
    return local_model.start_worker(
        app,
        lock_path,
        "event_series_translation",
        lambda stopping: process(tx, save_translation, stopping),
        ready=caption_adapter.translation_runtime,
    )
