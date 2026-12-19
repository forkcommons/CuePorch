"""Workspace controls for generated caption and subtitle jobs."""

import csv
from datetime import datetime, timezone
import io
import json
import math
import re
import secrets
import time
import unicodedata

from flask import abort, render_template, request

import ai_usage
from browser_account_security import json_mutation, private, same_origin, secure_site
from library_languages import language_tag
from team_accounts import note
from team_group_roles import EFFECTIVE_ROLE


SCHEMA = """
CREATE TABLE IF NOT EXISTS team_ai_policy(
 singleton INTEGER PRIMARY KEY CHECK(singleton=1), revision TEXT NOT NULL, settings TEXT NOT NULL);
""" + ai_usage.SCHEMA
FEATURES = {"caption": "Generate captions", "translation": "Translate subtitles",
            "form_localization": "Translate registration forms",
            "ai_details": "Generate video details", "ai_chapters": "Generate chapters",
            "ai_script": "Generate scripts", "ai_highlights": "Generate highlights", "ai_dubbing": "Generate dubbed audio",
            "live_caption": "Generate live and replay captions"}
DEFAULTS = {
    "features": {key: {"enabled": True, "administrators": True} for key in FEATURES},
    "dictionary": [],
    "viewer_questions": False,
    "result_limit": None,
    "member_restrictions": {},
    "soft_limits": {"jobs": None, "audio_seconds": None, "tokens": None},
}
MAX_TERMS = 200
USAGE_RANGES = {"7d": 7, "30d": 30, "90d": 90}


def load(con):
    row = con.execute("SELECT revision,settings FROM team_ai_policy WHERE singleton=1").fetchone()
    if not row:
        return "", DEFAULTS | {"soft_limits": dict(DEFAULTS["soft_limits"])}
    settings = DEFAULTS | json.loads(row["settings"])
    settings["features"] = DEFAULTS["features"] | settings["features"]
    soft_limits = dict(DEFAULTS["soft_limits"])
    if isinstance(settings.get("soft_limits"), dict):
        soft_limits.update({key: settings["soft_limits"][key]
                            for key in ai_usage.SOFT_LIMIT_KEYS if key in settings["soft_limits"]})
    settings["soft_limits"] = soft_limits
    return row["revision"], settings


def validate(settings, previous, member_ids):
    if isinstance(settings, dict):
        settings = {key: previous[key] for key in ("result_limit", "member_restrictions", "soft_limits")} | settings
    if not isinstance(settings, dict) or settings.keys() != DEFAULTS.keys():
        abort(400, "Supply generation settings and the subtitle dictionary.")
    limit = settings["result_limit"]
    if limit is not None and (type(limit) is not int or not 0 <= limit <= 1_000_000):
        abort(400, "Enter a 30-day AI result limit between 0 and 1,000,000, or leave it blank.")
    if type(settings["viewer_questions"]) is not bool:
        abort(400, "Choose whether viewers can ask video questions.")
    features = settings["features"]
    if isinstance(features, dict):
        for added in ("ai_dubbing", "form_localization"):
            if added not in features:
                features = features | {added: previous["features"][added]}
    if not isinstance(features, dict) or features.keys() != FEATURES.keys():
        abort(400, "Choose settings for the listed generation workflows.")
    for rule in features.values():
        if (not isinstance(rule, dict) or rule.keys() != {"enabled", "administrators"}
                or any(type(value) is not bool for value in rule.values())):
            abort(400, "Use the listed workflow controls.")
    restrictions = settings["member_restrictions"]
    if (not isinstance(restrictions, dict) or restrictions.keys() - member_ids
            or any(not isinstance(blocked, list) or len(blocked) > len(FEATURES)
                   or any(not isinstance(feature, str) or feature not in FEATURES for feature in blocked)
                   or len(blocked) != len(set(blocked)) for blocked in restrictions.values())):
        abort(400, "Choose an active workspace member and listed AI workflows.")
    terms = validate_dictionary(settings["dictionary"])
    soft = settings["soft_limits"]
    if not isinstance(soft, dict) or soft.keys() != set(ai_usage.SOFT_LIMIT_KEYS):
        abort(400, "Choose optional soft usage limits for jobs, audio seconds and tokens, or leave them blank.")
    soft_limits = {}
    for key in ai_usage.SOFT_LIMIT_KEYS:
        value = soft[key]
        if value is not None and (type(value) is not int or not 0 <= value <= ai_usage.SOFT_LIMIT_MAX[key]):
            abort(400, "Enter soft AI usage limits as whole numbers of zero or more, or leave them blank.")
        soft_limits[key] = value
    return dict(features=features, dictionary=terms, viewer_questions=settings["viewer_questions"], result_limit=limit,
                member_restrictions={member: sorted(blocked) for member, blocked in restrictions.items() if blocked},
                soft_limits=soft_limits)


def validate_dictionary(dictionary, *, limit=MAX_TERMS, status=400):
    if not isinstance(dictionary, list) or len(dictionary) > limit:
        abort(status, f"Use up to {limit} dictionary entries.")
    terms = []
    seen = set()
    for entry in dictionary:
        if (not isinstance(entry, dict) or entry.keys() != {"language", "source", "preferred"}
                or any(not isinstance(value, str) or not 1 <= len(value.strip()) <= 100
                       or re.search(r"[\x00-\x1f<>]", value) for value in entry.values())):
            abort(status, "Each dictionary line needs a language, original phrase and preferred phrase.")
        language = "*" if entry["language"].strip() == "*" else language_tag(entry["language"])
        source, preferred = entry["source"].strip(), entry["preferred"].strip()
        key = (language, source.lower())
        if key in seen:
            abort(status, "Each original phrase can appear once per language.")
        seen.add(key)
        terms.append(dict(language=language, source=source, preferred=preferred))
    return terms


def restriction(con, feature, member, settings=None, *, job=None, check_capacity=True):
    settings = load(con)[1] if settings is None else settings
    rule = settings["features"][feature]
    if not rule["enabled"]:
        return "This workflow is disabled in workspace AI settings."
    if member is not None:
        row = con.execute(f"""SELECT {EFFECTIVE_ROLE} AS role FROM team_member m
            WHERE m.id=? AND m.removed IS NULL""", (member,)).fetchone()
        if not row or (row["role"] != "owner" and (row["role"] != "admin" or not rule["administrators"])):
            return "Your team role cannot run this workflow under workspace AI settings."
        if feature in settings["member_restrictions"].get(member, ()):
            return "This workflow is disabled for your account in workspace AI settings."
    return ai_usage.limit_reason(con, settings["result_limit"], job) if check_capacity else None


def apply_dictionary(cues, language, entries):
    applicable = [entry for entry in entries if entry["language"] in ("*", language)]
    if not applicable:
        return cues
    # Exact language entries take precedence over all-language entries for the same phrase.
    terms = {entry["source"].lower(): entry["preferred"] for entry in sorted(
        applicable, key=lambda item: item["language"] != "*",
    )}
    ordered = sorted(terms, key=len, reverse=True)
    alternatives = "|".join(f"({re.escape(term)})" for term in ordered)
    pattern = re.compile(rf"(?<!\w)(?:{alternatives})(?!\w)", re.IGNORECASE)

    def preferred(text):
        # Preserve WebVTT formatting and entities while matching prose case-insensitively.
        return "".join(
            chunk if index % 2 else pattern.sub(lambda match: terms[ordered[match.lastindex - 1]], chunk)
            for index, chunk in enumerate(re.split(r"(<[^<>]*>|&(?:\w+|#\d+|#x[0-9a-fA-F]+);)", text))
        )

    return [dict(cue, text=preferred(cue["text"])) for cue in cues]


def usage_report(con):
    output = io.StringIO()
    writer = csv.writer(output)
    writer.writerow(("requested_at_utc", "workflow", "job_id", "work_id", "requested_by", "language", "status",
                     "published_cues", "event_id", "completed_at_utc", "backend", "model"))
    cutoff = time.time() - 90 * 86400
    for job in con.execute("""WITH jobs AS (
        SELECT j.id,j.work,j.language,j.created,j.requested_by,j.state,
            CASE WHEN j.requested_by IS NULL AND j.state='complete' AND j.cue_count=0
                THEN NULL ELSE j.cue_count END AS cue_count,NULL AS event,NULL AS workflow
        FROM caption_job j
        UNION ALL SELECT id,work,source_language,created,requested_by,state,NULL,NULL,NULL FROM library_ai_draft
        UNION ALL SELECT id,NULL,NULL,created,requested_by,state,NULL,event,NULL FROM studio_script_job
        UNION ALL SELECT id,CASE WHEN series LIKE 'form:video:%' THEN substr(series,12) END,
            language,created,member,state,NULL,CASE WHEN series LIKE 'form:event:%' THEN substr(series,12)
            WHEN series NOT LIKE 'form:%' THEN replace(series,'event:','') END,
            CASE WHEN series LIKE 'form:%' THEN 'form_localization'
                 WHEN series LIKE 'event:%' THEN 'event_landing_translation' ELSE 'event_series_translation' END
            FROM live_series_translation
        ), history AS (
        SELECT j.*,COALESCE(j.workflow,a.step) AS step,CASE
            WHEN a.status='rejected' AND j.state='queued' THEN 'rejected'
            WHEN a.status='waiting' AND j.state='queued' THEN 'waiting'
            ELSE j.state END AS public_state
        FROM jobs j JOIN action a ON a.id=j.id
        )
        SELECT h.id,h.work,h.language,h.created,h.requested_by,h.public_state,h.cue_count,
            h.event,h.step,r.completed,r.backend,r.model
        FROM history h LEFT JOIN team_ai_result r ON r.id=h.id
        WHERE h.created>=? OR r.completed>=?
        UNION ALL
        SELECT r.id,r.work,r.language,NULL,NULL,'complete',r.cues,r.event,r.workflow,r.completed,r.backend,r.model
        FROM team_ai_result r WHERE r.completed>=? AND NOT EXISTS (SELECT 1 FROM history h WHERE h.id=r.id)
        ORDER BY created DESC,id""",
        (cutoff, cutoff, cutoff),
    ):
        writer.writerow((utc_timestamp(job["created"]), job["step"], job["id"], job["work"],
                         spreadsheet_text(job["requested_by"]), job["language"], job["public_state"], job["cue_count"],
                         job["event"], utc_timestamp(job["completed"]), job["backend"], spreadsheet_text(job["model"])))
    response = private(output.getvalue())
    response.mimetype = "text/csv"
    response.headers["Content-Disposition"] = 'attachment; filename="cueporch-ai-usage.csv"'
    return response


def utc_timestamp(value):
    if value is None:
        return ""
    try:
        return datetime.fromtimestamp(value, timezone.utc).isoformat()
    except (OverflowError, OSError, ValueError):
        return ""


def spreadsheet_text(value):
    if not isinstance(value, str) or not value:
        return value
    index = 0
    while index < len(value):
        code = ord(value[index])
        if not (value[index].isspace() or code < 0x20 or 0x7f <= code <= 0x9f
                or unicodedata.category(value[index]) == "Cf"):
            break
        index += 1
    if index < len(value) and value[index] in ("=", "+", "-", "@"):
        return "'" + value
    return value


def usage_timestamp(value, *, end_of_day=False):
    text = value.strip()
    if not text:
        return None
    try:
        parsed_epoch = float(text)
    except ValueError:
        parsed_epoch = None
    if parsed_epoch is not None:
        if (not math.isfinite(parsed_epoch)
                or not ai_usage.MIN_USAGE_EPOCH <= parsed_epoch <= ai_usage.MAX_USAGE_EPOCH):
            abort(400, "Enter a valid usage date or timestamp.")
        return parsed_epoch
    normalized = text[:-1] + "+00:00" if text.endswith(("Z", "z")) else text
    try:
        parsed = datetime.fromisoformat(normalized)
    except ValueError:
        abort(400, "Enter a valid usage date such as 2026-12-18 or an ISO timestamp.")
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}", text):
        if end_of_day:
            parsed = parsed.replace(hour=23, minute=59, second=59, microsecond=999999)
        else:
            parsed = parsed.replace(hour=0, minute=0, second=0, microsecond=0)
    try:
        epoch = parsed.timestamp()
    except (OverflowError, OSError, ValueError):
        abort(400, "Enter a valid usage date such as 2026-12-18 or an ISO timestamp.")
    if not math.isfinite(epoch) or not ai_usage.MIN_USAGE_EPOCH <= epoch <= ai_usage.MAX_USAGE_EPOCH:
        abort(400, "Enter a valid usage date such as 2026-12-18 or an ISO timestamp.")
    return epoch


def usage_filters(args, *, now=None):
    current = time.time() if now is None else float(now)
    raw_range = (args.get("range") or "").strip().lower()
    if raw_range and raw_range not in (*USAGE_RANGES, "all", "custom"):
        abort(400, "Choose a usage range of 7d, 30d, 90d or all.")
    since = usage_timestamp(args.get("since", "")) if args.get("since") else None
    until = usage_timestamp(args.get("until", ""), end_of_day=True) if args.get("until") else None
    if raw_range in USAGE_RANGES:
        days = USAGE_RANGES[raw_range]
        since = current - days * 86400 if since is None else since
        until = current if until is None else until
        key = raw_range
    elif raw_range in ("all", "custom"):
        key = raw_range
    elif since is not None or until is not None:
        key = "custom"
    else:
        key = "30d"
        since, until = current - 30 * 86400, current
    if since is not None and until is not None and since > until:
        abort(400, "The usage start must be before the end.")
    filters = dict(feature=(args.get("feature") or "").strip() or None,
                   backend=(args.get("backend") or "").strip() or None,
                   workspace=(args.get("workspace") or "").strip() or None)
    return filters, dict(key=key, since=since, until=until)


def ai_usage_csv(rows):
    output = io.StringIO()
    writer = csv.writer(output)
    writer.writerow(("started_at_utc", "ended_at_utc", "job_id", "feature", "workspace", "actor", "member_id",
                     "backend", "backend_provider", "backend_model", "status", "error", "duration_seconds",
                     "audio_seconds", "tokens", "cues", "work_id", "event_id", "language", "metadata"))
    for row in rows:
        writer.writerow((utc_timestamp(row["started_at"]), utc_timestamp(row["ended_at"]),
                         spreadsheet_text(row["job_id"]), spreadsheet_text(row["feature"]),
                         spreadsheet_text(row["workspace"]), spreadsheet_text(row["actor"]),
                         spreadsheet_text(row["member_id"]), spreadsheet_text(row["backend_kind"]),
                         spreadsheet_text(row["backend_provider"]), spreadsheet_text(row["backend_model"]),
                         spreadsheet_text(row["status"]), spreadsheet_text(row["error"]),
                         round(float(row["duration_seconds"] or 0), 3),
                         round(float(row["audio_seconds"] or 0), 3), int(row["tokens"] or 0),
                         "" if row["cues"] is None else row["cues"],
                         spreadsheet_text(row["work_id"]), spreadsheet_text(row["event_id"]),
                         spreadsheet_text(row["language"]), spreadsheet_text(row["metadata"])))
    return output.getvalue()


def register(app, tx, origin, operator_name, team_member):
    def actor(con):
        member = team_member(con)
        name = operator_name(con)
        if not name:
            abort(403)
        return name, member["id"] if member else None

    def owner(con):
        member = team_member(con)
        name = operator_name(con)
        if not name or (member and member["role"] != "owner"):
            abort(403, "Open AI settings with the workspace Owner or installation credential.")
        return name

    @app.get("/team/ai")
    def team_ai_page():
        secure_site(origin)
        return private(render_template("team_ai_policy.html", features=FEATURES, max_terms=MAX_TERMS,
                                       usage_features=ai_usage.FEATURE_LABELS))

    @app.route("/api/team/ai", methods=("GET", "PUT"))
    def team_ai_settings():
        secure = secure_site(origin)
        same_origin(secure)
        request.max_content_length = 256 * 1024
        body = json_mutation(secure, "X-CuePorch-Team") if request.method == "PUT" else None
        with tx() as con:
            name = owner(con)
            revision, settings = load(con)
            members = [dict(row) for row in con.execute(f"""SELECT m.id,m.name,m.email,{EFFECTIVE_ROLE} AS role
                FROM team_member m WHERE m.removed IS NULL ORDER BY m.name,m.email""")]
            member_ids = {member["id"] for member in members}
            settings = settings | {"member_restrictions": {
                member: features for member, features in settings["member_restrictions"].items() if member in member_ids
            }}
            if body is not None:
                if body.get("revision") != revision:
                    abort(409, "AI settings changed. Reload before saving.")
                settings, revision = validate(body.get("settings"), settings, member_ids), secrets.token_hex(16)
                con.execute("""INSERT INTO team_ai_policy VALUES(1,?,?) ON CONFLICT(singleton)
                    DO UPDATE SET revision=excluded.revision,settings=excluded.settings""",
                    (revision, json.dumps(settings)))
                note(con, name, "ai_policy_changed", "workspace")
            limits = ai_usage.soft_limit_status(con, settings)
            return private(dict(revision=revision, settings=settings, members=members,
                                usage=ai_usage.summary(con, settings["result_limit"]),
                                soft_limits=limits, warnings=limits["warnings"]))

    @app.get("/api/team/ai/usage")
    def team_ai_usage():
        secure = secure_site(origin)
        same_origin(secure)
        with tx() as con:
            owner(con)
            return usage_report(con)

    @app.route("/api/ai/usage", methods=("GET",))
    @app.route("/api/ai/usage.csv", methods=("GET",))
    def ai_usage_report():
        secure = secure_site(origin)
        same_origin(secure)
        with tx() as con:
            owner(con)
            _, settings = load(con)
            filters, window = usage_filters(request.args)
            output_format = (request.args.get("format") or "").strip().lower()
            if request.path.endswith(".csv") or output_format == "csv":
                if output_format not in ("", "csv"):
                    abort(400, "Choose JSON or CSV usage output.")
                rows = ai_usage.ledger_rows(con, since=window["since"], until=window["until"],
                                            feature=filters["feature"], backend=filters["backend"],
                                            workspace=filters["workspace"], limit=ai_usage.EXPORT_LIMIT + 1)
                truncated = len(rows) > ai_usage.EXPORT_LIMIT
                if truncated:
                    rows = rows[:ai_usage.EXPORT_LIMIT]
                response = private(ai_usage_csv(rows))
                response.mimetype = "text/csv"
                response.headers["Content-Disposition"] = 'attachment; filename="cueporch-ai-usage-ledger.csv"'
                if truncated:
                    response.headers["X-CuePorch-Usage-Truncated"] = "1"
                return response
            if output_format not in ("", "json"):
                abort(400, "Choose JSON or CSV usage output.")
            report = ai_usage.ledger_report(con, since=window["since"], until=window["until"],
                                            feature=filters["feature"], backend=filters["backend"],
                                            workspace=filters["workspace"])
            limits = ai_usage.soft_limit_status(con, settings)
            return private(dict(
                generated_at=ai_usage.iso_utc(time.time()),
                range=dict(key=window["key"], since=ai_usage.iso_utc(window["since"]),
                           until=ai_usage.iso_utc(window["until"]),
                           since_epoch=window["since"], until_epoch=window["until"]),
                filters=filters, **report, soft_limits=limits, warnings=limits["warnings"],
            ))

    return actor
