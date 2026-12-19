"""Workspace controls for generated caption and subtitle jobs."""

import csv
from datetime import datetime, timezone
import io
import json
from pathlib import Path
import re
import secrets
import threading
import time

from flask import abort, render_template, request

import ai_usage
from browser_account_security import json_mutation, private, same_origin, secure_site
from library_languages import language_tag
from team_accounts import active_member, active_member_condition, note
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
}
MAX_TERMS = 200
_PROVIDERS = {}
_PROVIDERS_LOCK = threading.Lock()


def configure(database, provider):
    """Remember the organization policy provider for this workspace database."""
    try:
        key = str(Path(database).resolve())
    except OSError:
        key = str(database)
    with _PROVIDERS_LOCK:
        if provider is None:
            _PROVIDERS.pop(key, None)
        else:
            _PROVIDERS[key] = provider


def _provider_for(con):
    provider = None
    try:
        rows = con.execute("PRAGMA database_list").fetchall()
        path = next((row[2] for row in rows if row[1] == "main" and row[2]), "")
        if path:
            try:
                key = str(Path(path).resolve())
            except OSError:
                key = path
            with _PROVIDERS_LOCK:
                provider = _PROVIDERS.get(key)
    except Exception:
        provider = None
    if provider is None:
        try:
            from flask import current_app, has_app_context
            if has_app_context():
                provider = current_app.extensions.get("organization_policy")
        except Exception:
            provider = None
    return provider


def _current_organization_policy(con):
    provider = _provider_for(con)
    if provider is None:
        return None
    try:
        value = provider() if callable(provider) else provider
        if hasattr(value, "current"):
            current = value.current()
        elif isinstance(value, dict):
            current = value
        else:
            current = None
    except Exception:
        return None
    if isinstance(current, dict) and current.get("decision") == "accepted":
        ai = current.get("ai")
        return ai if isinstance(ai, dict) else None
    return None


def organization_ai(con):
    """Accepted organization-wide AI restrictions for this workspace, if any."""
    ai = _current_organization_policy(con)
    if not ai:
        return None
    disabled = ai.get("disabled_features")
    disabled = {item for item in disabled if isinstance(item, str) and item in FEATURES} if isinstance(disabled, list) else set()
    limit = ai.get("result_limit")
    if type(limit) is not int or limit < 0:
        limit = None
    viewer_questions = ai.get("viewer_questions")
    if not disabled and limit is None and viewer_questions is not False:
        return None
    return dict(disabled_features=disabled, result_limit=limit,
                viewer_questions=viewer_questions is not False)


def _stricter_limit(local, organization):
    if organization is None:
        return local
    if local is None:
        return organization
    return min(local, organization)


def validate_organization(settings):
    """Validate the optional AI cap stored in an organization policy."""
    if settings is None:
        return dict(disabled_features=[], result_limit=None, viewer_questions=True)
    if not isinstance(settings, dict) or settings.keys() - {
        "disabled_features", "result_limit", "viewer_questions"
    }:
        abort(400, "Use the listed organization AI policy controls.")
    disabled = settings.get("disabled_features", [])
    if (not isinstance(disabled, list)
            or any(not isinstance(item, str) or item not in FEATURES for item in disabled)
            or len(disabled) != len(set(disabled))):
        abort(400, "Choose listed AI workflows for the organization policy.")
    limit = settings.get("result_limit")
    if limit is not None and (type(limit) is not int or not 0 <= limit <= 1_000_000):
        abort(400, "Enter an organization AI result limit between 0 and 1,000,000, or leave it blank.")
    viewer_questions = settings.get("viewer_questions", True)
    if type(viewer_questions) is not bool:
        abort(400, "Choose whether organization viewers can ask video questions.")
    return dict(disabled_features=sorted(disabled), result_limit=limit,
                viewer_questions=viewer_questions)


def viewer_questions(con):
    local = load(con)[1]["viewer_questions"]
    organization = organization_ai(con)
    return bool(local and (organization is None or organization["viewer_questions"]))


def load(con):
    row = con.execute("SELECT revision,settings FROM team_ai_policy WHERE singleton=1").fetchone()
    if not row:
        return "", DEFAULTS
    settings = DEFAULTS | json.loads(row["settings"])
    settings["features"] = DEFAULTS["features"] | settings["features"]
    return row["revision"], settings


def validate(settings, previous, member_ids):
    if isinstance(settings, dict):
        settings = {key: previous[key] for key in ("result_limit", "member_restrictions")} | settings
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
    return dict(features=features, dictionary=terms, viewer_questions=settings["viewer_questions"], result_limit=limit,
                member_restrictions={member: sorted(blocked) for member, blocked in restrictions.items() if blocked})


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
        row = active_member(con, member, columns=f"m.id,{EFFECTIVE_ROLE} AS role")
        if not row or (row["role"] != "owner" and (row["role"] != "admin" or not rule["administrators"])):
            return ("Your team account is suspended or no longer active."
                    if not row else "Your team role cannot run this workflow under workspace AI settings.")
        if feature in settings["member_restrictions"].get(member, ()):
            return "This workflow is disabled for your account in workspace AI settings."
    organization = organization_ai(con)
    if organization is not None:
        if feature in organization["disabled_features"]:
            return "This workflow is disabled by your organization policy."
        limit = _stricter_limit(settings["result_limit"], organization["result_limit"])
    else:
        limit = settings["result_limit"]
    return ai_usage.limit_reason(con, limit, job) if check_capacity else None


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
    return datetime.fromtimestamp(value, timezone.utc).isoformat() if value is not None else ""


def spreadsheet_text(value):
    if value and (value.lstrip()[:1] in ("=", "+", "-", "@") or value.startswith(("\t", "\r", "\n"))):
        return "'" + value
    return value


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
        return private(render_template("team_ai_policy.html", features=FEATURES, max_terms=MAX_TERMS))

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
                FROM team_member m WHERE {active_member_condition('m')} ORDER BY m.name,m.email""")]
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
            organization = organization_ai(con)
            effective_limit = _stricter_limit(
                settings["result_limit"],
                organization["result_limit"] if organization is not None else None,
            )
            return private(dict(revision=revision, settings=settings, members=members,
                                usage=ai_usage.summary(con, effective_limit)))

    @app.get("/api/team/ai/usage")
    def team_ai_usage():
        secure = secure_site(origin)
        same_origin(secure)
        with tx() as con:
            owner(con)
            return usage_report(con)

    return actor
