"""Durable accounting for completed workspace results and every AI job attempt."""

from datetime import datetime, timezone
import json
import math
import os
import sqlite3
import time

import caption_adapter
import local_model


SCHEMA = """
CREATE TABLE IF NOT EXISTS team_ai_result(
    id TEXT PRIMARY KEY, workflow TEXT NOT NULL, backend TEXT NOT NULL, model TEXT NOT NULL,
    completed REAL NOT NULL, work TEXT, event TEXT, language TEXT, cues INTEGER);
CREATE INDEX IF NOT EXISTS team_ai_result_completed ON team_ai_result(completed);
CREATE TABLE IF NOT EXISTS ai_usage_ledger(
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    job_id TEXT NOT NULL,
    feature TEXT NOT NULL,
    workspace TEXT NOT NULL DEFAULT '',
    actor TEXT NOT NULL DEFAULT '',
    member_id TEXT,
    backend_kind TEXT NOT NULL DEFAULT 'local',
    backend_provider TEXT NOT NULL DEFAULT '',
    backend_model TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL,
    error TEXT,
    started_at REAL NOT NULL,
    ended_at REAL,
    duration_seconds REAL NOT NULL DEFAULT 0,
    audio_seconds REAL NOT NULL DEFAULT 0,
    tokens INTEGER NOT NULL DEFAULT 0,
    cues INTEGER,
    work_id TEXT,
    event_id TEXT,
    language TEXT,
    metadata TEXT,
    UNIQUE(job_id, feature));
CREATE INDEX IF NOT EXISTS ai_usage_ledger_started ON ai_usage_ledger(started_at);
CREATE INDEX IF NOT EXISTS ai_usage_ledger_feature ON ai_usage_ledger(feature);
CREATE INDEX IF NOT EXISTS ai_usage_ledger_backend ON ai_usage_ledger(backend_kind);
CREATE INDEX IF NOT EXISTS ai_usage_ledger_workspace ON ai_usage_ledger(workspace);
CREATE INDEX IF NOT EXISTS ai_usage_ledger_feature_started ON ai_usage_ledger(feature,started_at);
CREATE INDEX IF NOT EXISTS ai_usage_ledger_backend_started ON ai_usage_ledger(backend_kind,started_at);
CREATE INDEX IF NOT EXISTS ai_usage_ledger_workspace_started ON ai_usage_ledger(workspace,started_at);
CREATE INDEX IF NOT EXISTS ai_usage_ledger_started_id ON ai_usage_ledger(started_at,id);
"""
WINDOW = 30 * 86400
MIN_USAGE_EPOCH = 0.0
MAX_USAGE_EPOCH = 32535215999.0
EXPORT_LIMIT = 10_000
LIMIT_REACHED = "The workspace's 30-day AI result limit has been reached. Ask the Owner to review AI settings."
LIVE_BACKEND = ("TextFlowKit", "")
SOFT_LIMIT_KEYS = ("jobs", "audio_seconds", "tokens")
SOFT_LIMIT_ENV = {
    "jobs": "CUEPORCH_AI_SOFT_JOBS",
    "audio_seconds": "CUEPORCH_AI_SOFT_AUDIO_SECONDS",
    "tokens": "CUEPORCH_AI_SOFT_TOKENS",
}
SOFT_LIMIT_MAX = {"jobs": 1_000_000, "audio_seconds": 10**12, "tokens": 10**12}
SUCCESS_STATUSES = frozenset({"completed", "complete", "ready", "saved", "draft", "rendered"})
PENDING_STATUSES = frozenset({"queued", "running", "rendering", "waiting", "listening"})
FEATURE_LABELS = {
    "caption": "Generate captions",
    "translation": "Translate subtitles",
    "form_localization": "Translate registration forms",
    "event_landing_translation": "Translate event landing pages",
    "event_series_translation": "Translate event series",
    "ai_details": "Generate video details",
    "ai_chapters": "Generate chapters",
    "ai_script": "Generate scripts",
    "ai_highlights": "Generate highlights",
    "ai_dubbing": "Generate dubbed audio",
    "live_caption": "Generate live captions",
    "replay_caption": "Generate replay captions",
    "studio_voice": "Follow teleprompter voice",
    "video_question": "Answer viewer questions",
    "auto_caption": "Generate automatic captions",
}
FEATURE_ORDER = tuple(FEATURE_LABELS)


def cloud_enabled(feature=None):
    mode = os.environ.get("CUEPORCH_AI_BACKEND_KIND", "").strip().casefold()
    if mode in ("cloud", "local"):
        return mode == "cloud"
    raw = os.environ.get("CUEPORCH_AI_CLOUD_FEATURES", "")
    features = {item.strip().casefold() for item in raw.split(",") if item.strip()}
    if not features:
        return False
    if "*" in features or "all" in features:
        return True
    return bool(feature and feature.casefold() in features)


def cloud_runtime():
    provider = os.environ.get("CUEPORCH_AI_CLOUD_PROVIDER", "").strip() or "Simulated Cloud"
    model = os.environ.get("CUEPORCH_AI_CLOUD_MODEL", "").strip() or "simulated-cloud-model"
    return provider, model


def backend_kind(provider="", model="", feature=None):
    mode = os.environ.get("CUEPORCH_AI_BACKEND_KIND", "").strip().casefold()
    if mode in ("cloud", "local"):
        return mode
    if cloud_enabled(feature):
        return "cloud"
    text = f"{provider or ''} {model or ''}".casefold()
    if any(marker in text for marker in (
            "cloud", "openai", "anthropic", "gemini", "azure", "bedrock", "elevenlabs", "deepgram")):
        return "cloud"
    return "local"


def resolve_backend(feature, provider="", model=""):
    if cloud_enabled(feature):
        return cloud_runtime()
    return provider or "", model or ""


def generation_backend(feature=None):
    if cloud_enabled(feature):
        return cloud_runtime()
    runtime = local_model.runtime()
    return "Ollama", runtime[1] if runtime else ""


def translation_backend(feature=None):
    if cloud_enabled(feature):
        return cloud_runtime()
    runtime = caption_adapter.translation_runtime()
    if isinstance(runtime, (tuple, list)) and len(runtime) >= 2 and isinstance(runtime[1], dict):
        model = runtime[1].get("TEXTFLOWKIT_TRANSLATE_MODEL", "")
        return "TextFlowKit / Ollama", model.strip() if isinstance(model, str) else ""
    return "TextFlowKit / Ollama", ""


def transcript_engine(transcript):
    try:
        metadata = json.loads(transcript) if isinstance(transcript, (bytes, bytearray)) else transcript
    except (ValueError, TypeError):
        metadata = None
    engine = metadata.get("engine") if isinstance(metadata, dict) else None
    return engine if isinstance(engine, str) else ""


def caption_backend(transcript, feature=None):
    if cloud_enabled(feature):
        return cloud_runtime()
    return "TextFlowKit", transcript_engine(transcript)


def live_backend(feature="live_caption"):
    if cloud_enabled(feature):
        return cloud_runtime()
    return LIVE_BACKEND


def workspace_identity(con):
    for query in ("SELECT institution FROM owner LIMIT 1", "SELECT label FROM team_branding WHERE id=1"):
        try:
            row = con.execute(query).fetchone()
        except sqlite3.OperationalError:
            continue
        if row and row[0]:
            return str(row[0])
    return ""


def estimate_tokens(*values):
    total = 0
    for value in values:
        if value is None:
            continue
        if isinstance(value, (bytes, bytearray)):
            text = value.decode("utf-8", errors="ignore")
        elif isinstance(value, str):
            text = value
        elif isinstance(value, (dict, list, tuple)):
            text = json.dumps(value, ensure_ascii=False, sort_keys=True)
        else:
            text = str(value)
        total += len(text)
    return int(math.ceil(total / 4.0)) if total else 0


def cue_seconds(cues):
    if not isinstance(cues, (list, tuple)):
        return 0.0
    total = 0.0
    for cue in cues:
        if not isinstance(cue, dict):
            continue
        start, end = cue.get("start"), cue.get("end")
        if isinstance(start, (int, float)) and isinstance(end, (int, float)) and end > start:
            total += (end - start) / 1000.0
    return round(total, 3)


def iso_utc(value):
    if value is None:
        return None
    try:
        return datetime.fromtimestamp(float(value), timezone.utc).isoformat().replace("+00:00", "Z")
    except (OverflowError, OSError, ValueError):
        return None


def normalize_backend(backend):
    if isinstance(backend, (tuple, list)):
        provider = str(backend[0]) if len(backend) > 0 and backend[0] is not None else ""
        model = str(backend[1]) if len(backend) > 1 and backend[1] is not None else ""
        return provider, model
    return (str(backend) if backend is not None else ""), ""


def limit_reason(con, limit, job=None):
    if limit is None or (job and con.execute("SELECT 1 FROM team_ai_result WHERE id=?", (job,)).fetchone()):
        return None
    used = con.execute("SELECT count(*) FROM team_ai_result WHERE completed>?", (time.time() - WINDOW,)).fetchone()[0]
    return LIMIT_REACHED if used >= limit else None


def _derive_actor(con, job, workflow):
    if workflow in ("ai_details", "ai_chapters", "ai_highlights", "ai_dubbing"):
        query = "SELECT requested_by AS actor,requested_member AS member FROM library_ai_draft WHERE id=?"
    elif workflow in ("caption", "translation"):
        query = "SELECT requested_by AS actor,requested_member AS member FROM caption_job WHERE id=?"
    elif workflow == "ai_script":
        query = "SELECT requested_by AS actor,requested_member AS member FROM studio_script_job WHERE id=?"
    elif workflow in ("form_localization", "event_landing_translation", "event_series_translation"):
        query = ("SELECT CASE WHEN member IS NULL THEN 'operator' ELSE 'team:' || member END AS actor,"
                 "member AS member FROM live_series_translation WHERE id=?")
    elif workflow == "live_caption":
        prefix = "live-captions-"
        if not job.startswith(prefix):
            return None, None
        event, separator, occurrence = job[len(prefix):].rpartition("-")
        if not separator:
            return None, None
        try:
            row = con.execute("SELECT member FROM live_caption_requester WHERE event=? AND occurrence=?",
                              (event, occurrence)).fetchone()
        except sqlite3.OperationalError:
            return None, None
        if row:
            member = row["member"]
            return (("team:" + member) if member else "operator"), member
        return None, None
    elif workflow == "replay_caption":
        prefix = "replay-captions-"
        if not job.startswith(prefix):
            return None, None
        parts = job[len(prefix):].rsplit("-", 2)
        if len(parts) != 3:
            return None, None
        event, occurrence, _ = parts
        try:
            row = con.execute("SELECT member FROM live_caption_requester WHERE event=? AND occurrence=?",
                              (event, occurrence)).fetchone()
        except sqlite3.OperationalError:
            return None, None
        if row:
            member = row["member"]
            return (("team:" + member) if member else "operator"), member
        return None, None
    elif workflow == "auto_caption":
        if not job.startswith("auto-caption-"):
            return None, None
        try:
            row = con.execute("""SELECT member FROM team_owned_work
                WHERE instr(?, 'auto-caption-' || work || '-')=1
                   OR ? = 'auto-caption-' || work
                ORDER BY length(work) DESC LIMIT 1""", (job, job)).fetchone()
        except sqlite3.OperationalError:
            return "operator", None
        if row:
            member = row["member"]
            return ("team:" + member), member
        return "operator", None
    else:
        return None, None
    try:
        row = con.execute(query, (job,)).fetchone()
    except sqlite3.OperationalError:
        return None, None
    return (row["actor"], row["member"]) if row else (None, None)


def _upsert_ledger(con, job, workflow, provider, model, *, work=None, event=None, language=None,
                   cues=None, status="completed", error=None, started_at=None, ended_at=None,
                   duration_seconds=None, audio_seconds=0.0, tokens=0, actor=None, member_id=None,
                   workspace=None, metadata=None, aggregate=False, kind=None):
    now = time.time()
    ended = float(ended_at) if ended_at is not None else now
    if started_at is not None:
        started = float(started_at)
    else:
        started = ended - max(0.0, float(duration_seconds or 0.0))
    if duration_seconds is None:
        duration = max(0.0, ended - started) if started_at is not None else 0.0
    else:
        duration = max(0.0, float(duration_seconds))
    audio = max(0.0, float(audio_seconds or 0.0))
    token_count = max(0, int(tokens or 0))
    explicit_kind = str(kind).strip().casefold() if kind is not None else ""
    if explicit_kind not in ("local", "cloud"):
        explicit_kind = ""
    kind_value = explicit_kind or backend_kind(provider, model, workflow)
    workspace_value = workspace if workspace is not None else workspace_identity(con)
    derived_actor, derived_member = (None, None)
    if actor is None:
        derived_actor, derived_member = _derive_actor(con, job, workflow)
    actor_value = actor if actor is not None else (derived_actor or "")
    member_value = member_id if member_id is not None else derived_member
    metadata_value = json.dumps(metadata, ensure_ascii=False, sort_keys=True) if metadata is not None else None
    existing = con.execute("SELECT * FROM ai_usage_ledger WHERE job_id=? AND feature=?",
                           (job, workflow)).fetchone()
    if existing is None:
        con.execute("""INSERT INTO ai_usage_ledger(job_id,feature,workspace,actor,member_id,backend_kind,
            backend_provider,backend_model,status,error,started_at,ended_at,duration_seconds,audio_seconds,
            tokens,cues,work_id,event_id,language,metadata)
            VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                    (job, workflow, workspace_value, actor_value or "", member_value, kind_value, provider, model,
                     status, error, started, ended, duration, audio, token_count, cues, work, event, language,
                     metadata_value))
        return
    if aggregate:
        new_started = min(existing["started_at"], started)
        new_ended = max(existing["ended_at"] or ended, ended)
        new_duration = float(existing["duration_seconds"] or 0) + duration
        new_audio = float(existing["audio_seconds"] or 0) + audio
        new_tokens = int(existing["tokens"] or 0) + token_count
        new_cues = ((existing["cues"] or 0) + (cues or 0)
                    if existing["cues"] is not None or cues is not None else None)
    else:
        new_started = min(existing["started_at"], started) if existing["started_at"] is not None else started
        new_ended = max(existing["ended_at"] or ended, ended)
        new_duration = max(float(existing["duration_seconds"] or 0), duration)
        new_audio = max(float(existing["audio_seconds"] or 0), audio)
        new_tokens = max(int(existing["tokens"] or 0), token_count)
        new_cues = cues if cues is not None else existing["cues"]
    new_provider = provider or existing["backend_provider"] or ""
    new_model = model or existing["backend_model"] or ""
    if explicit_kind:
        new_kind = explicit_kind
    elif new_provider == existing["backend_provider"] and new_model == existing["backend_model"]:
        new_kind = existing["backend_kind"]
    else:
        new_kind = backend_kind(new_provider, new_model, workflow)
    new_actor = actor_value or existing["actor"] or ""
    new_member = member_value if member_value is not None else existing["member_id"]
    new_workspace = workspace_value or existing["workspace"] or ""
    new_work = work if work is not None else existing["work_id"]
    new_event = event if event is not None else existing["event_id"]
    new_language = language if language is not None else existing["language"]
    new_metadata = metadata_value if metadata_value is not None else existing["metadata"]
    con.execute("""UPDATE ai_usage_ledger SET workspace=?,actor=?,member_id=?,backend_kind=?,
        backend_provider=?,backend_model=?,status=?,error=?,started_at=?,ended_at=?,duration_seconds=?,
        audio_seconds=?,tokens=?,cues=?,work_id=?,event_id=?,language=?,metadata=?
        WHERE job_id=? AND feature=?""",
                (new_workspace, new_actor, new_member, new_kind, new_provider, new_model, status, error,
                 new_started, new_ended, new_duration, new_audio, new_tokens, new_cues, new_work, new_event,
                 new_language, new_metadata, job, workflow))


def record(con, job, workflow, backend, *, work=None, event=None, language=None, cues=None,
           status="completed", error=None, started_at=None, ended_at=None, duration_seconds=None,
           audio_seconds=0.0, tokens=0, actor=None, member_id=None, workspace=None, metadata=None,
           aggregate=False, result_id=None, backend_kind=None):
    provider, model = normalize_backend(backend)
    ended = float(ended_at) if ended_at is not None else time.time()
    if status in SUCCESS_STATUSES:
        con.execute("""INSERT INTO team_ai_result VALUES(?,?,?,?,?,?,?,?,?) ON CONFLICT(id) DO NOTHING""",
                    (result_id if result_id is not None else job, workflow, provider, model, ended, work, event,
                     language, cues))
    _upsert_ledger(con, job, workflow, provider, model, work=work, event=event, language=language,
                   cues=cues, status=status, error=error, started_at=started_at, ended_at=ended,
                   duration_seconds=duration_seconds, audio_seconds=audio_seconds, tokens=tokens,
                   actor=actor, member_id=member_id, workspace=workspace, metadata=metadata,
                   aggregate=aggregate, kind=backend_kind)


def record_failure(con, job, workflow, backend, *, error=None, status="failed", **kwargs):
    if status in SUCCESS_STATUSES:
        status = "failed"
    record(con, job, workflow, backend, status=status, error=error, **kwargs)


def active_duration(row, ended_at):
    """Return cumulative active execution seconds without counting queue downtime.

    Running rows retain the earliest started_at plus completed-attempt duration in
    duration_seconds; ended_at records the start of the current execution window.
    """
    stored = max(0.0, float(row["duration_seconds"] or 0.0))
    ended = max(0.0, float(ended_at))
    if row["status"] != "running":
        return stored
    started = float(row["started_at"] or 0.0)
    attempt_started = row["ended_at"]
    if attempt_started is None:
        return max(stored, max(0.0, ended - started))
    attempt_started = float(attempt_started)
    if stored >= max(0.0, attempt_started - started):
        return max(stored, max(0.0, ended - started))
    return stored + max(0.0, ended - attempt_started)


def update_ledger(con, job, workflow, *, status, error=None, backend=None, backend_kind=None, **fields):
    provider, model = normalize_backend(backend) if backend is not None else ("", "")
    _upsert_ledger(con, job, workflow, provider, model, status=status, error=error,
                   kind=backend_kind, **fields)


def summary(con, limit):
    breakdown = [dict(row) for row in con.execute("""SELECT backend,model,count(*) AS completed
        FROM team_ai_result WHERE completed>? GROUP BY backend,model ORDER BY backend,model""",
        (time.time() - WINDOW,))]
    return dict(limit=limit, completed=sum(row["completed"] for row in breakdown), backends=breakdown)


def _parse_limit(value, key):
    if value is None:
        return None
    if type(value) is int and 0 <= value <= SOFT_LIMIT_MAX[key]:
        return value
    return None


def active_soft_limits(settings=None):
    configured = {}
    if isinstance(settings, dict):
        candidate = settings.get("soft_limits") if "soft_limits" in settings else settings
        if isinstance(candidate, dict):
            configured = candidate
    limits = {}
    for key in SOFT_LIMIT_KEYS:
        value = _parse_limit(configured.get(key), key)
        if value is None:
            raw = os.environ.get(SOFT_LIMIT_ENV[key], "").strip()
            if raw:
                try:
                    value = _parse_limit(int(raw), key)
                except ValueError:
                    value = None
        limits[key] = value
    return limits


def soft_limit_status(con, settings=None, *, now=None):
    limits = active_soft_limits(settings)
    current = time.time() if now is None else float(now)
    cutoff = current - WINDOW
    row = con.execute("""SELECT count(*) AS jobs, coalesce(sum(audio_seconds),0) AS audio_seconds,
        coalesce(sum(tokens),0) AS tokens FROM ai_usage_ledger WHERE started_at>?""", (cutoff,)).fetchone()
    used = {
        "jobs": int(row["jobs"] or 0),
        "audio_seconds": round(float(row["audio_seconds"] or 0), 3),
        "tokens": int(row["tokens"] or 0),
    }
    remaining, percent, items, warnings = {}, {}, {}, []
    overall = "ok"
    for key in SOFT_LIMIT_KEYS:
        limit, value = limits[key], used[key]
        if limit is None:
            remaining[key], percent[key] = None, None
            items[key] = dict(limit=None, used=value, remaining=None, percent=None, status="unlimited")
            continue
        left = max(0, limit - value) if key == "jobs" else max(0.0, round(limit - value, 3))
        percentage = 100.0 if limit == 0 else round(min(999.0, value / limit * 100.0), 1)
        if value >= limit:
            state = "reached"
            overall = "reached"
        elif limit and value / limit >= 0.8:
            state = "warning"
            if overall != "reached":
                overall = "warning"
        else:
            state = "ok"
        remaining[key], percent[key] = left, percentage
        items[key] = dict(limit=limit, used=value, remaining=left, percent=percentage, status=state)
        label = "30-day " + key.replace("_", " ")
        if state == "reached":
            warnings.append(f"Soft usage cap reached for {label}: {value} of {limit} used. "
                            "Work is not blocked by this soft cap; review workspace AI usage.")
        elif state == "warning":
            warnings.append(f"Approaching soft usage cap for {label}: {value} of {limit} used ({percentage}%). "
                            "Work is not blocked by soft caps.")
    return dict(window_days=30, window_start=iso_utc(cutoff), window_end=iso_utc(current),
                limits=limits, used=used, remaining=remaining, percent=percent, items=items,
                status=overall, warnings=warnings)


def _ledger_filter(*, since=None, until=None, feature=None, backend=None, workspace=None):
    clauses, params = [], []
    if since is not None:
        clauses.append("started_at>=?")
        params.append(float(since))
    if until is not None:
        clauses.append("started_at<=?")
        params.append(float(until))
    if feature:
        clauses.append("feature=?")
        params.append(feature)
    if workspace:
        clauses.append("workspace=?")
        params.append(workspace)
    if backend:
        needle = str(backend).strip().casefold()
        if needle in ("local", "cloud"):
            clauses.append("backend_kind=?")
            params.append(needle)
        else:
            clauses.append("(instr(lower(backend_provider),?)>0 OR instr(lower(backend_model),?)>0)")
            params.extend((needle, needle))
    return (" WHERE " + " AND ".join(clauses)) if clauses else "", params


def ledger_rows(con, *, since=None, until=None, feature=None, backend=None, workspace=None, limit=None):
    where, params = _ledger_filter(since=since, until=until, feature=feature, backend=backend,
                                   workspace=workspace)
    query = "SELECT * FROM ai_usage_ledger" + where + " ORDER BY started_at DESC,id DESC"
    if limit is not None:
        query += " LIMIT ?"
        params = [*params, max(0, int(limit))]
    return con.execute(query, params).fetchall()


def _aggregate():
    return dict(jobs=0, succeeded=0, failed=0, in_progress=0, audio_seconds=0.0, tokens=0,
                duration_seconds=0.0)


def _status_outcome(status):
    value = (status or "").casefold()
    if value in SUCCESS_STATUSES:
        return "succeeded"
    if value in PENDING_STATUSES:
        return "in_progress"
    return "failed"


def _add(bucket, row):
    jobs = int(row["jobs"] or 0)
    bucket["jobs"] += jobs
    bucket[_status_outcome(row["status"])] += jobs
    bucket["audio_seconds"] += float(row["audio_seconds"] or 0)
    bucket["tokens"] += int(row["tokens"] or 0)
    bucket["duration_seconds"] += float(row["duration_seconds"] or 0)


def _backend_label(kind, provider, model):
    parts = [kind.title()]
    if provider:
        parts.append(provider)
    if model:
        parts.append(model)
    return " · ".join(parts)


def _feature_rank(feature):
    return (FEATURE_ORDER.index(feature) if feature in FEATURE_ORDER else len(FEATURE_ORDER), feature)


def _finish_metrics(bucket):
    bucket["audio_seconds"] = round(bucket["audio_seconds"], 3)
    bucket["duration_seconds"] = round(bucket["duration_seconds"], 3)
    return bucket


def ledger_report(con, *, since=None, until=None, feature=None, backend=None, workspace=None):
    where, params = _ledger_filter(since=since, until=until, feature=feature, backend=backend,
                                   workspace=workspace)
    groups = con.execute("""SELECT feature,backend_kind,backend_provider,backend_model,status,
        count(*) AS jobs,coalesce(sum(audio_seconds),0) AS audio_seconds,
        coalesce(sum(tokens),0) AS tokens,coalesce(sum(duration_seconds),0) AS duration_seconds
        FROM ai_usage_ledger""" + where + """
        GROUP BY feature,backend_kind,backend_provider,backend_model,status""", params).fetchall()
    totals = _aggregate()
    statuses = {}
    features, backends, breakdown = {}, {}, {}
    for row in groups:
        feature_key = row["feature"]
        provider = row["backend_provider"] or ""
        model = row["backend_model"] or ""
        kind = (row["backend_kind"] or "").casefold()
        if kind not in ("local", "cloud"):
            kind = backend_kind(provider, model, feature_key)
        jobs = int(row["jobs"] or 0)
        raw_status = row["status"]
        statuses[raw_status] = statuses.get(raw_status, 0) + jobs
        _add(totals, row)
        label = _backend_label(kind, provider, model)
        feature_item = features.get(feature_key)
        if feature_item is None:
            feature_item = features[feature_key] = _aggregate() | dict(
                feature=feature_key, label=FEATURE_LABELS.get(feature_key, feature_key.replace("_", " ").title()),
                backends={})
        _add(feature_item, row)
        backend_key = (kind, provider, model)
        backend_item = backends.get(backend_key)
        if backend_item is None:
            backend_item = backends[backend_key] = _aggregate() | dict(
                backend=kind, backend_kind=kind, provider=provider, model=model, label=label)
        _add(backend_item, row)
        feature_backend = feature_item["backends"].get(backend_key)
        if feature_backend is None:
            feature_backend = feature_item["backends"][backend_key] = _aggregate() | dict(
                backend=kind, backend_kind=kind, provider=provider, model=model, label=label)
        _add(feature_backend, row)
        breakdown_key = (feature_key, kind, provider, model)
        breakdown_item = breakdown.get(breakdown_key)
        if breakdown_item is None:
            breakdown_item = breakdown[breakdown_key] = _aggregate() | dict(
                feature=feature_key, feature_label=FEATURE_LABELS.get(feature_key, feature_key),
                backend=kind, backend_kind=kind, provider=provider, model=model, label=label)
        _add(breakdown_item, row)
    finished_backends = [_finish_metrics(item) for _, item in
                         sorted(backends.items(), key=lambda pair: (pair[0][0], pair[0][1], pair[0][2]))]
    finished_features = []
    for key in sorted(features, key=_feature_rank):
        item = features[key]
        item["backends"] = [_finish_metrics(entry) for _, entry in sorted(
            item["backends"].items(), key=lambda pair: (pair[0][0], pair[0][1], pair[0][2]))]
        finished_features.append(_finish_metrics(item))
    finished_breakdown = [_finish_metrics(item) for _, item in sorted(
        breakdown.items(),
        key=lambda pair: (_feature_rank(pair[0][0]), pair[0][1], pair[0][2], pair[0][3]))]
    totals["statuses"] = dict(sorted(statuses.items()))
    return dict(totals=_finish_metrics(totals), features=finished_features,
                backends=finished_backends, breakdown=finished_breakdown)
