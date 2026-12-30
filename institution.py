"""Institution-scoped operator policy, screening grants and complaint records."""

import argparse
from collections import Counter
import csv
import errno
import io
import hashlib
import hmac
import json
import math
import os
import re
import secrets
import shutil
import zipfile
import sqlite3
import time
import tempfile
import uuid
from contextlib import closing, contextmanager
from datetime import datetime, timezone
from pathlib import Path
from threading import Lock, Thread
from urllib.parse import urlsplit

from flask import (
    Flask,
    Request,
    Response,
    abort,
    g,
    has_request_context,
    jsonify,
    redirect,
    render_template,
    request,
    send_file,
    stream_with_context,
    url_for,
)
from waitress import serve

from media_tools import format_duration
import agent_ready
import network_runtime
import safe_json

from cueporch import dump, verify
from catalog import video_version_key
import analytics_reports
import account_email
import account_notices
import account_recovery
import account_totp
import account_email_factor
import audience_accounts
import audience_comments
import content_rating
import event_api
import event_imported_replay
import organization
import organization_access
import organization_live_analytics
import event_series_pages
import vimeo_cutover_disposition
import vimeo_event_series
import vimeo_group_recreation
import event_series_translation
import event_registrants
import event_simulcast
import facebook_live
import linkedin_live
import youtube_live
import event_webhooks
from browser_account_security import has_session_cookie, is_loopback, private, same_origin, secure_site, workspace_session
import community_analytics
import creator_profiles
import creator_private_mode
import desktop_workspaces
import library_actions
import premiere_link
import library_appearance
import library_caption_jobs
import library_ai_drafts
import library_video_questions
import local_model
import studio_scripts
import ai_usage
import team_ai_policy
import workspace_capacity
import library_details
import library_discovery
import public_search_metadata
import library_embed
import library_events
import library_folder_privacy
import library_folders
import library_hubspot_bridge
import library_hubspot_folders
import library_hubspot_media_events
import library_file_links
import folder_slack
import library_languages
import library_listing
import library_interactivity
import library_ratings
import library_registration
import library_showcases
import library_analytics
import library_peer_handoff
import library_protected_media
import library_privacy
import library_share
import library_thumbnail
import library_timeline
import library_trash
import library_upload
import hubspot_crm
import mailchimp_crm
import constant_contact_crm
import campaign_monitor_crm
import keap_crm
import salesforce_crm
import library_mailchimp_forms
import library_list_registration
import library_salesforce_video_engagement
import marketo_crm
import event_hubspot_outbound
import event_contact_delivery
import event_hubspot_engagement
import event_marketo_engagement
import library_integrations
import intake_watch
import adobe_express
import social_publication
import social_metrics
import library_worker
import cloudfront_bandwidth
import media_bandwidth
import registration_return
import review_feedback
import review_links
import review_push
import subtitle_translation_batches
import team_accounts
import team_saml
import team_scim
import team_group_roles
import team_sessions
import team_brand_kits
import team_branding
import vimeo_seller_exports
import team_sharing_policy
import team_workspaces
import timeline_jobs
import vimeo_analytics_history
import vimeo_privacy
import unified_presets
import workspace_preset_import
import workspace_activity
import workspace_help
import workspace_updates
import workspace_oauth
from review_settings import new_upload as create_upload_review

STEPS = (
    "intake",
    "caption",
    "translation",
    *library_ai_drafts.FEATURES,
    studio_scripts.STEP,
    adobe_express.STEP,
    event_hubspot_outbound.STEP,
    event_hubspot_engagement.STEP,
    "publication",
    "replay",
    "migration",
    "grant",
    "catalog",
    "moderation",
    audience_comments.STEP,
    "restoration",
)
SCHEMA = """
CREATE TABLE IF NOT EXISTS policy(step TEXT PRIMARY KEY, required INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS action(id TEXT PRIMARY KEY,step TEXT NOT NULL,payload TEXT NOT NULL,
 status TEXT NOT NULL,decision TEXT,actor TEXT,created REAL NOT NULL);
CREATE TABLE IF NOT EXISTS grant_access(id TEXT PRIMARY KEY,work TEXT NOT NULL,origin TEXT NOT NULL,
 starts REAL NOT NULL,ends REAL NOT NULL,agreement TEXT NOT NULL,audience TEXT NOT NULL,version TEXT NOT NULL,
 secret_hash TEXT NOT NULL,revoked INTEGER NOT NULL DEFAULT 0);
CREATE TABLE IF NOT EXISTS screening_session(token_hash TEXT PRIMARY KEY,grant_id TEXT NOT NULL,expires REAL NOT NULL);
CREATE TABLE IF NOT EXISTS route(kind TEXT,slug TEXT,destination TEXT,description TEXT,public_record INTEGER,
 current_action TEXT,PRIMARY KEY(kind,slug));
CREATE TABLE IF NOT EXISTS pending_route(kind TEXT,slug TEXT,action_id TEXT,PRIMARY KEY(kind,slug));
CREATE TABLE IF NOT EXISTS case_hold(case_id TEXT PRIMARY KEY,work TEXT NOT NULL,active INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS case_change(action_id TEXT PRIMARY KEY,case_id TEXT NOT NULL,work TEXT NOT NULL,active INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS complaint(id TEXT PRIMARY KEY,work TEXT NOT NULL,secret_hash TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS case_event(id INTEGER PRIMARY KEY,case_id TEXT,kind TEXT,details TEXT,actor TEXT,at REAL);
"""


def digest(value):
    return hashlib.sha256(value.encode()).hexdigest()


class _JSONRequest(Request):
    def get_json(self, force=False, silent=False, cache=True):
        try:
            value = super().get_json(force=force, silent=silent, cache=cache)
        except RecursionError as error:
            if silent:
                return None
            return self.on_json_loading_failed(error)
        if not safe_json.within_depth(value):
            if silent:
                return None
            return self.on_json_loading_failed(ValueError("JSON is nested too deeply."))
        return value


def auto_caption_work(tx, work, collection, *, actor=None, member=None):
    """Generate captions once through workspace policy and record each attempt."""
    from caption_adapter import caption_work
    import subtitles

    files = work.get("files") or []
    media = next((item for item in files if item.get("role") in ("playback", "original")), None)
    media_key = (media.get("sha256") or media.get("path")) if media else None
    work_id = work.get("id") or "unknown"
    stable_id = f"auto-caption-{work_id}" + (f"-{media_key}" if media_key else "")
    usage_id = f"{stable_id}-{uuid.uuid4().hex}"
    had_caption = any(item.get("role") == "caption" for item in files)

    def media_language(transcript=None):
        if media and media.get("language"):
            return media["language"]
        if transcript is not None:
            try:
                payload = transcript if isinstance(transcript, dict) else json.loads(
                    transcript.decode("utf-8-sig") if isinstance(transcript, (bytes, bytearray))
                    else transcript
                )
            except (TypeError, ValueError, UnicodeError):
                payload = None
            if isinstance(payload, dict) and isinstance(payload.get("language"), str) and payload["language"]:
                return payload["language"]
        return work.get("source_language") or work.get("language")

    def restriction():
        with tx() as con:
            return team_ai_policy.restriction(con, "caption", member, job=stable_id)

    original_length = len(files)
    backend = ai_usage.caption_backend(None, "auto_caption")
    backend_kind = ai_usage.backend_kind(
        *ai_usage.normalize_backend(backend), feature="auto_caption")

    def captured(transcript=None):
        provider, model = ai_usage.normalize_backend(backend)
        if (transcript is not None and not model and provider == "TextFlowKit"
                and backend_kind != "cloud"):
            model = ai_usage.transcript_engine(transcript) or model
        return (provider, model), backend_kind

    started = time.time()
    try:
        transcript = caption_work(work, collection, restriction=restriction)
    except Exception as error:
        ended = time.time()
        backend_value, backend_kind_value = captured()
        with tx() as con:
            ai_usage.record_failure(con, usage_id, "auto_caption", backend_value,
                                    status="failed", error=str(error) or type(error).__name__,
                                    work=work_id, language=media_language(),
                                    started_at=started, ended_at=ended,
                                    duration_seconds=ended - started, audio_seconds=0, tokens=0,
                                    actor=actor, member_id=member,
                                    backend_kind=backend_kind_value)
        raise
    ended = time.time()
    if transcript is not None:
        backend_value, backend_kind_value = captured(transcript)
        with tx() as con:
            reason = team_ai_policy.restriction(con, "caption", member, job=stable_id)
            if reason:
                del work.setdefault("files", [])[original_length:]
                work["caption_status"] = reason
                ai_usage.record_failure(con, usage_id, "auto_caption", backend_value,
                                        status="blocked", error=reason, work=work_id,
                                        language=media_language(transcript),
                                        started_at=started, ended_at=ended,
                                        duration_seconds=ended - started,
                                        audio_seconds=work.get("duration_seconds") or 0,
                                        tokens=ai_usage.estimate_tokens(transcript),
                                        actor=actor, member_id=member,
                                        backend_kind=backend_kind_value)
            else:
                added = work.setdefault("files", [])[original_length:]
                language = (next((item.get("language") for item in added
                                  if item.get("role") == "caption"), None)
                            or media_language(transcript))
                audio_seconds, tokens = work.get("duration_seconds") or 0, ai_usage.estimate_tokens(transcript)
                try:
                    caption_file = next(item for item in added if item.get("role") == "caption")
                    digest = caption_file.get("sha256")
                    if not isinstance(digest, str) or not digest:
                        raise ValueError("The generated caption track is unavailable.")
                    cues = subtitles.parse((collection / "objects" / digest).read_bytes(), "vtt")
                    audio_seconds = ai_usage.cue_seconds(cues)
                    tokens = ai_usage.estimate_tokens(transcript, cues)
                except (OSError, ValueError, StopIteration):
                    pass
                ai_usage.record(con, usage_id, "auto_caption", backend_value,
                                work=work_id, language=language, status="completed",
                                started_at=started, ended_at=ended, duration_seconds=ended - started,
                                audio_seconds=audio_seconds, tokens=tokens,
                                actor=actor, member_id=member, result_id=stable_id,
                                backend_kind=backend_kind_value)
    elif media and not had_caption and work.get("caption_status"):
        error = work["caption_status"]
        backend_value, backend_kind_value = captured()
        with tx() as con:
            reason = team_ai_policy.restriction(con, "caption", member, job=stable_id)
            ai_usage.record_failure(con, usage_id, "auto_caption", backend_value,
                                    status="blocked" if reason and reason == error else "failed",
                                    error=error, work=work_id, language=media_language(),
                                    started_at=started, ended_at=ended,
                                    duration_seconds=ended - started, audio_seconds=0, tokens=0,
                                    actor=actor, member_id=member,
                                    backend_kind=backend_kind_value)


SCHEMA_VERSION = 2


def _sha256_file(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def _verify_sha256_manifest(manifest_path, base_dir):
    lines = [
        line for line in manifest_path.read_text(encoding="utf8").splitlines()
        if line.strip()
    ]
    if not lines:
        raise RuntimeError("Pre-migration backup checksum manifest is empty.")
    for line in lines:
        parts = line.split("  ", 1)
        if len(parts) != 2 or not re.fullmatch(r"[0-9a-f]{64}", parts[0]):
            raise RuntimeError("Pre-migration backup checksum manifest is malformed.")
        expected, name = parts
        target = (base_dir / name).resolve()
        if target.parent != base_dir.resolve() or not target.is_file():
            raise RuntimeError(f"Pre-migration backup is missing required file: {name}")
        actual = _sha256_file(target)
        if actual != expected:
            raise RuntimeError(f"Pre-migration backup checksum mismatch for {name}")


def _read_existing_schema_state(db_path):
    if not db_path.is_file() or db_path.stat().st_size == 0:
        return 0, False
    uri = db_path.resolve().as_uri() + "?mode=ro"
    with closing(sqlite3.connect(uri, uri=True, timeout=30)) as ro:
        ro.execute("PRAGMA busy_timeout=30000")
        row = ro.execute("PRAGMA user_version").fetchone()
        version = int(row[0]) if row else 0
        has_tables = ro.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' LIMIT 1"
        ).fetchone() is not None
        return version, has_tables


def _backup_sqlite_file(src_path, dst_path, *, expected_version=None):
    dst = Path(dst_path)
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(str(dst), flags, 0o600)
        try:
            if hasattr(os, "fchmod"):
                os.fchmod(fd, 0o600)
        finally:
            os.close(fd)
    except FileExistsError:
        _chmod_if_possible(dst, 0o600)
    with closing(sqlite3.connect(src_path.resolve().as_uri() + "?mode=ro", uri=True, timeout=30)) as src:
        src.execute("PRAGMA busy_timeout=30000")
        with closing(sqlite3.connect(dst, timeout=30)) as target:
            src.backup(target)
            # Switch backed-up DB out of WAL so read-only checks and archive storage
            # leave no -wal/-shm sidecars behind.
            target.execute("PRAGMA journal_mode=DELETE")
            target.commit()
    _chmod_if_possible(dst, 0o600)
    for suffix in ("-wal", "-shm"):
        sidecar = Path(f"{dst}{suffix}")
        if sidecar.exists():
            _chmod_if_possible(sidecar, 0o600)
    with closing(sqlite3.connect(dst.resolve().as_uri() + "?mode=ro", uri=True, timeout=30)) as check:
        integrity = [row[0] for row in check.execute("PRAGMA integrity_check").fetchall()]
        if integrity != ["ok"]:
            raise RuntimeError(f"integrity_check failed for {dst.name}: {integrity!r}")
        if expected_version is not None:
            backed_version = int(check.execute("PRAGMA user_version").fetchone()[0])
            if backed_version != expected_version:
                raise RuntimeError(
                    f"Backed-up database schema version {backed_version} does not match source {expected_version}."
                )


def _chmod_if_possible(path, mode):
    try:
        os.chmod(path, mode)
    except OSError:
        pass


def _create_pre_migration_backup(db_path, root, current_schema, target_schema):
    if db_path.is_symlink():
        raise RuntimeError(f"Refusing to back up symlinked database path: {db_path}")
    backups_root = db_path.parent / "backups"
    if backups_root.is_symlink():
        raise RuntimeError(f"Refusing to write pre-migration backup through symlink: {backups_root}")
    org_db = db_path.parent / "organization.sqlite"
    if org_db.is_symlink():
        raise RuntimeError(f"Refusing to back up symlinked organization database: {org_db}")
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    backup_name = f"pre-schema-{target_schema}-{stamp}"
    backup_dir = backups_root / backup_name
    suffix = 1
    while backup_dir.exists():
        backup_name = f"pre-schema-{target_schema}-{stamp}-{suffix}"
        backup_dir = backups_root / backup_name
        suffix += 1
    staging = backups_root / f".{backup_name}.{secrets.token_hex(4)}.tmp"
    try:
        backups_root.mkdir(mode=0o700, parents=True, exist_ok=True)
        _chmod_if_possible(backups_root, 0o700)
        staging.mkdir(mode=0o700, parents=False, exist_ok=False)
        _chmod_if_possible(staging, 0o700)
        backup_db = staging / db_path.name
        _backup_sqlite_file(db_path, backup_db, expected_version=current_schema)
        _chmod_if_possible(backup_db, 0o600)
        backed_files = [backup_db]
        if (org_db.is_file() and org_db.stat().st_size > 0
                and org_db.resolve() != db_path.resolve()):
            backup_org = staging / org_db.name
            _backup_sqlite_file(org_db, backup_org)
            _chmod_if_possible(backup_org, 0o600)
            backed_files.append(backup_org)
        manifest_src = Path(root) / "manifest.json"
        if manifest_src.is_file():
            manifest_dst = staging / "manifest.json"
            shutil.copy2(manifest_src, manifest_dst)
            _chmod_if_possible(manifest_dst, 0o600)
            backed_files.append(manifest_dst)
        sums_path = staging / "SHA256SUMS.txt"
        lines = [f"{_sha256_file(path)}  {path.name}" for path in backed_files]
        sums_path.write_text("\n".join(lines) + "\n", encoding="utf8", newline="\n")
        _chmod_if_possible(sums_path, 0o600)
        _verify_sha256_manifest(sums_path, staging)
        os.replace(staging, backup_dir)
        return backup_dir
    except Exception as exc:
        shutil.rmtree(staging, ignore_errors=True)
        raise RuntimeError(
            f"Pre-migration backup failed before upgrading database schema "
            f"{current_schema} to {target_schema}; live database was left untouched: {exc}"
        ) from exc


def create_app(root, database, operator, institution, simulation=None, *,
               initial_branding=None, organization_policy=None, server=True):
    if len(operator) < 24:
        raise ValueError(
            "Supply a private operator credential of at least 24 characters"
        )
    verify(root)
    from library_analytics import configured_proxies
    trusted_proxies = configured_proxies()
    manifest = json.loads((root / "manifest.json").read_text(encoding="utf8"))
    if manifest["institution"] != institution:
        raise ValueError("Collection does not belong to this institution")
    works = {work["id"]: work for work in manifest["works"]}
    if str(database) != ":memory:":
        db_path = Path(database)
        pre_schema, has_tables = _read_existing_schema_state(db_path)
        if pre_schema > SCHEMA_VERSION:
            raise RuntimeError(
                f"Database schema version {pre_schema} is newer than supported version "
                f"{SCHEMA_VERSION}; upgrade CuePorch or restore a pre-migration backup."
            )
        if has_tables and pre_schema < SCHEMA_VERSION:
            _create_pre_migration_backup(db_path, root, pre_schema, SCHEMA_VERSION)
    with closing(sqlite3.connect(database, timeout=30)) as db, db:
        db.execute("PRAGMA busy_timeout=30000")
        db.execute("PRAGMA journal_mode=WAL")
        db.execute("PRAGMA synchronous=NORMAL")
        db.executescript(
            "BEGIN IMMEDIATE;\n"
            + SCHEMA
            + library_worker.SCHEMA
            + library_folders.SCHEMA
            + library_file_links.SCHEMA
            + library_folder_privacy.SCHEMA
            + library_upload.SCHEMA
            + library_peer_handoff.SCHEMA
            + library_privacy.SCHEMA
            + unified_presets.SCHEMA
            + library_protected_media.SCHEMA
            + library_share.SCHEMA
            + library_trash.SCHEMA
            + library_actions.SCHEMA
            + premiere_link.SCHEMA
            + library_appearance.SCHEMA
            + library_caption_jobs.SCHEMA
            + library_ai_drafts.SCHEMA
            + library_video_questions.SCHEMA
            + studio_scripts.SCHEMA
            + team_ai_policy.SCHEMA
            + subtitle_translation_batches.SCHEMA
            + library_details.SCHEMA
            + library_discovery.SCHEMA
            + audience_accounts.SCHEMA
            + vimeo_group_recreation.SCHEMA
            + vimeo_cutover_disposition.SCHEMA
            + account_totp.SCHEMA
            + account_email.SCHEMA
            + account_notices.SCHEMA
            + account_email_factor.SCHEMA
            + account_recovery.SCHEMA
            + team_accounts.SCHEMA
            + team_saml.SCHEMA
            + team_scim.SCHEMA
            + team_group_roles.SCHEMA
            + team_sessions.SCHEMA
            + vimeo_seller_exports.SCHEMA
            + team_branding.SCHEMA
            + team_brand_kits.SCHEMA
            + team_sharing_policy.SCHEMA
            + team_workspaces.SCHEMA
            + workspace_help.SCHEMA
            + workspace_activity.SCHEMA
            + workspace_updates.SCHEMA
            + workspace_oauth.SCHEMA
            + intake_watch.SCHEMA
            + folder_slack.SCHEMA
            + social_publication.SCHEMA
            + library_interactivity.SCHEMA
            + library_ratings.SCHEMA
            + library_registration.SCHEMA
            + library_mailchimp_forms.SCHEMA
            + library_list_registration.SCHEMA
            + library_salesforce_video_engagement.SCHEMA
            + registration_return.SCHEMA
            + library_events.SCHEMA
            + event_series_pages.SCHEMA
            + vimeo_event_series.SCHEMA
            + event_series_translation.SCHEMA
            + library_hubspot_bridge.SCHEMA
            + library_hubspot_folders.SCHEMA
            + library_hubspot_media_events.SCHEMA
            + event_contact_delivery.SCHEMA
            + event_api.SCHEMA
            + organization_live_analytics.SCHEMA
            + event_webhooks.SCHEMA
            + library_showcases.SCHEMA
            + library_showcases.channel_protected.SCHEMA
            + library_analytics.SCHEMA
            + vimeo_analytics_history.SCHEMA
            + cloudfront_bandwidth.SCHEMA
            + media_bandwidth.SCHEMA
            + library_timeline.SCHEMA
            + timeline_jobs.SCHEMA
            + library_thumbnail.SCHEMA
            + review_links.SCHEMA
            + "CREATE TABLE IF NOT EXISTS owner(institution TEXT PRIMARY KEY);"
        )
        existing = db.execute("SELECT institution FROM owner").fetchone()
        if existing and existing[0] != institution:
            raise ValueError("Policy database belongs to another institution")
        db.execute("INSERT OR IGNORE INTO owner VALUES(?)", (institution,))
        if initial_branding and not db.execute("SELECT 1 FROM team_branding WHERE id=1").fetchone():
            team_branding.save_identity(db, institution, *initial_branding)
        team_accounts.initialize_permissions(db)
        library_privacy.initialize(db)
        library_folder_privacy.initialize(db)
        team_saml.initialize(db)
        library_protected_media.initialize(db)
        event_registrants.initialize(db)
        event_simulcast.migrate(db)
        event_marketo_engagement.initialize(db)
        team_sessions.initialize(db)
        library_caption_jobs.initialize(db)
        library_ai_drafts.initialize(db)
        workspace_updates.initialize(db)
        workspace_oauth.migrate_drive_connection(db)
        social_publication.migrate(db)
        intake_watch.migrate(db)
        folder_slack.migrate(db)
        vimeo_analytics_history.initialize(db)
        db.row_factory = sqlite3.Row
        unified_presets.backfill_legacy(db)
        current_schema = db.execute("PRAGMA user_version").fetchone()[0]
        if current_schema > SCHEMA_VERSION:
            raise RuntimeError(
                f"Database schema version {current_schema} is newer than supported version "
                f"{SCHEMA_VERSION}; upgrade CuePorch or restore a pre-migration backup."
            )
        if current_schema < SCHEMA_VERSION:
            db.execute(f"PRAGMA user_version={SCHEMA_VERSION}")
    app = Flask(__name__)
    app.request_class = _JSONRequest
    app.extensions["account_reset_delivery"] = account_recovery.ResetDelivery()
    app.config["MAX_CONTENT_LENGTH"] = 65536
    app.config["WORKSPACE_COOKIE_SCOPE"] = hmac.digest(
        operator.encode(), b"CuePorch workspace cookie", "sha256",
    ).hex()[:32]

    @app.context_processor
    def organization_identity_navigation():
        return {
            "organization_identity_available": "organization_link_page" in app.view_functions,
            "organization_account_link_available": (
                "account_link_page" in app.view_functions
            ),
            "organization_members_available": (
                "organization_members_page" in app.view_functions
            ),
        }

    @contextmanager
    def tx(*, write=True):
        if write:
            local_model.check_worker_write()
        con = sqlite3.connect(database, timeout=30)
        con.row_factory = sqlite3.Row
        frame = local_model.begin_publications() if write else None
        try:
            con.execute("PRAGMA busy_timeout=30000")
            con.execute("PRAGMA foreign_keys=ON")
            con.execute("BEGIN IMMEDIATE" if write else "BEGIN")
            yield con
            if write:
                with local_model.worker_publication():
                    local_model.check_worker_write()
                    con.commit()
                    local_model.commit_publications(frame)
            else:
                con.commit()
        except BaseException:
            con.rollback()
            if frame is not None:
                local_model.abort_publications(frame)
            raise
        finally:
            con.close()

    def bearer():
        return request.headers.get("Authorization", "").removeprefix("Bearer ")

    operator_keys = {
        "operator": operator,
        **json.loads(os.environ.get("CUEPORCH_OPERATOR_KEYS", "{}")),
    }
    if any(
        not isinstance(value, str) or len(value) < 24
        for value in operator_keys.values()
    ):
        raise ValueError("Each operator credential must contain at least 24 characters")

    configured_origin = os.environ.get("CUEPORCH_PUBLIC_URL", "")
    team_origin = library_analytics.source_origin(configured_origin)

    @app.context_processor
    def account_session_navigation():
        return {
            "viewer_signed_in": has_session_cookie("viewer", team_origin),
        }
    app.extensions["registration_sign_on"] = registration_return.SignOn(
        tx, operator, team_origin, app.extensions["account_reset_delivery"],
    )

    def team_member(con=None, *, touch=True):
        if not has_request_context():
            return None
        auth_header = request.headers.get("Authorization")
        has_marker = auth_header == "Bearer " + team_accounts.SESSION_MARKER
        owner_read_cookie = auth_header is None and request.method in ("GET", "HEAD")
        if not has_marker and not owner_read_cookie:
            return None
        secure = secure_site(team_origin, required=has_marker)
        if secure is None:
            return None
        if owner_read_cookie and not workspace_session("team", secure):
            return None
        same_origin(secure)
        if con is not None:
            row = team_accounts.current(con, secure, touch=touch)
        else:
            with closing(sqlite3.connect(database, timeout=30)) as lookup:
                lookup.row_factory = sqlite3.Row
                with lookup:
                    row = team_accounts.current(lookup, secure, touch=touch)
        if owner_read_cookie and (not row or row["role"] != "owner"):
            return None
        return row

    @app.context_processor
    def workspace_nav_auth_context():
        if not has_request_context():
            return {}
        secure = secure_site(team_origin, required=False)
        authenticated = False
        is_manager = False
        if secure is not None and workspace_session("team", secure):
            try:
                with tx(write=False) as con:
                    row = team_accounts.current(con, secure, touch=False)
                    authenticated = row is not None
                    is_manager = bool(row and row["role"] in team_accounts.MANAGERS)
            except sqlite3.Error:
                authenticated = False
                is_manager = False
        public_deployment = bool(
            team_origin.startswith("https://")
            or not is_loopback(urlsplit(request.host_url).hostname)
        )
        return {
            "team_signed_in": authenticated,
            "team_manager_signed_in": is_manager,
            "team_nav_authenticated": authenticated,
            "operator_nav_hidden": public_deployment and not authenticated,
        }

    def team_contributor(con=None, *, touch=True):
        member = team_member(con, touch=touch)
        if not member:
            abort(403)
        if con is not None:
            allowed = team_accounts.member_can(con, member, "upload")
        else:
            role = member["role"]
            allowed = (role in team_accounts.MANAGERS
                       or "upload" in team_accounts.ROLE_CAPABILITIES.get(role, ()))
        if not allowed:
            abort(403)
        return member

    def operator_name(con=None, *, touch=True):
        if actor := g.get("event_api_actor"):
            return actor
        actor = next(
            (
                name
                for name, key in operator_keys.items()
                if hmac.compare_digest(bearer().encode(), key.encode())
            ),
            None,
        )
        if actor is not None:
            return actor
        member = team_member(con, touch=touch)
        return team_accounts.actor_id(member) if member and member["role"] in team_accounts.MANAGERS else None

    def staff(con=None, *, touch=True):
        actor = operator_name(con, touch=touch)
        if not actor:
            abort(403)
        return actor

    def live_actor():
        actor = operator_name()
        if actor:
            return actor
        member = team_member()
        if member and "live" in team_accounts.ROLE_CAPABILITIES.get(member["role"], ()):
            return team_accounts.actor_id(member)
        abort(403)

    def folder_privacy_actor(con, folder):
        actor = operator_name(con)
        if actor:
            return actor
        member = team_member(con)
        if not member:
            abort(403)
        if request.method != "GET" and (
                request.headers.get(team_accounts.MUTATION_HEADER) != "1" or not request.is_json):
            abort(403)
        if not team_accounts.member_can(con, member, "folders", folder=folder):
            abort(404)
        if request.method != "GET" and not team_accounts.member_can(con, member, "publish", folder=folder):
            abort(403)
        return team_accounts.actor_id(member)

    cloudfront_bandwidth.register(app, tx, staff)

    def credential_owner(con=None, *, touch=True):
        if g.get("event_api_actor"):
            abort(403, "Only the workspace Owner can manage these credentials.")
        actor = staff(con, touch=touch)
        member = team_member(con, touch=touch)
        if member and member["role"] != "owner":
            abort(403, "Only the workspace Owner can manage these credentials.")
        return actor

    vimeo_seller_exports.register(app, tx, credential_owner, team_origin)
    workspace_brand = team_branding.register(app, tx, staff, institution, team_origin)
    ai_actor = team_ai_policy.register(app, tx, team_origin, operator_name, team_member)
    sharing_access, enforce_sharing = team_sharing_policy.register(
        app, tx, team_origin, team_member, operator_name, organization_policy,
    )
    app.extensions["organization_policy"] = organization_policy
    team_ai_policy.configure(database, organization_policy)
    workspace_preset_import.register(app, tx, staff, credential_owner, team_origin, enforce_sharing)
    workspace_help.register(app, tx, team_origin, team_member, operator_name,
                            os.environ.get("CUEPORCH_SUPPORT_CONTACT", "Institutional support inbox"),
                            os.environ.get("CUEPORCH_SUPPORT_HOURS", ""))
    workspace_updates.register(app, tx, team_origin, team_member, operator_name)

    def action(con, uid, step, payload):
        if step not in STEPS:
            abort(400)
        encoded = json.dumps(payload, sort_keys=True)
        row = con.execute("SELECT * FROM action WHERE id=?", (uid,)).fetchone()
        if row:
            if row["step"] != step or row["payload"] != encoded:
                abort(409)
            return row["status"]
        gate = con.execute(
            "SELECT required FROM policy WHERE step=?", (step,)
        ).fetchone()
        status = "waiting" if gate and gate[0] else "eligible"
        decision = None if status == "waiting" else "automatic"
        con.execute(
            "INSERT INTO action VALUES(?,?,?,?,?,?,?)",
            (uid, step, encoded, status, decision, None, time.time()),
        )
        return status

    def apply_routes(con):
        pending = con.execute("""SELECT p.*,a.payload FROM pending_route p JOIN action a
            ON a.id=p.action_id WHERE a.status='eligible'""").fetchall()
        for row in pending:
            if library_trash.hidden(con, "work", row["slug"]) or library_protected_media.managed(con, row["slug"]):
                continue
            data = json.loads(row["payload"])
            if not data.get("public_record") and creator_private_mode.restricted(con, row["slug"]):
                continue
            con.execute(
                """INSERT INTO route VALUES(?,?,?,?,?,?)
                ON CONFLICT(kind,slug) DO UPDATE SET destination=excluded.destination,
                description=excluded.description,public_record=MAX(route.public_record,excluded.public_record),
                current_action=excluded.current_action""",
                (
                    row["kind"],
                    row["slug"],
                    data["destination"],
                    data.get("description", ""),
                    bool(data.get("public_record")),
                    row["action_id"],
                ),
            )
            con.execute(
                "DELETE FROM pending_route WHERE kind=? AND slug=?",
                (row["kind"], row["slug"]),
            )

        changes = con.execute("""SELECT c.* FROM case_change c JOIN action a ON a.id=c.action_id
            WHERE a.status='eligible' ORDER BY a.created""").fetchall()
        for change in changes:
            con.execute(
                "INSERT OR REPLACE INTO case_hold VALUES(?,?,?)",
                (change["case_id"], change["work"], change["active"]),
            )
            con.execute(
                "DELETE FROM case_change WHERE action_id=?", (change["action_id"],)
            )
        library_privacy.apply_pending(con)

    @app.after_request
    def cache(response):
        response.headers["Cache-Control"] = "private, no-store"
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers.setdefault("Referrer-Policy", "same-origin")
        return response

    @app.get("/healthz")
    def healthz():
        return (
            jsonify(ok=True, service="cueporch", version=network_runtime.app_version()),
            200,
            {"Cache-Control": "no-store"},
        )

    @app.get("/ready")
    def ready():
        unhealthy = local_model.unhealthy_workers()
        if unhealthy:
            return (
                jsonify(
                    ok=False, ready=False,
                    unhealthy_workers=[item.as_dict() for item in unhealthy],
                ),
                503,
                {"Cache-Control": "no-store"},
            )
        try:
            with tx(write=False) as con:
                con.execute("SELECT 1").fetchone()
            manifest_ok = (root / "manifest.json").is_file()
        except (OSError, sqlite3.Error):
            manifest_ok = False
        if not manifest_ok:
            return (
                jsonify(ok=False, ready=False),
                503,
                {"Cache-Control": "no-store"},
            )
        return (
            jsonify(ok=True, ready=True, version=network_runtime.app_version()),
            200,
            {"Cache-Control": "no-store"},
        )

    @app.get("/operator")
    def console():
        with tx(write=False) as con:
            brand = team_branding.read(con, institution)
            _, picks = library_discovery.picks(con)
            entries = public_listing(con) if picks else {}
            featured = [library_discovery.entry_payload(entries[item]) for item in picks if item in entries]
            public_search = team_sharing_policy.public_search_allowed(con, team_origin)
        return render_template("console.html", brand=brand, featured=featured[:6], public_search=public_search)

    @app.get("/operator/search")
    def operator_search():
        query = request.args.get("q", "").strip()[:120]
        if request.args.get("scope") == "watch":
            with tx(write=False) as con:
                if not team_sharing_policy.public_search_allowed(con, team_origin):
                    abort(403, "This workspace prohibits public search for signed-in team members.")
            return redirect(url_for("catalog", q=query))
        return redirect(url_for("library_console", q=query))

    # Keep credentials in process memory. After a process restart a new request can
    # resume from disk using the same source identity and work checkpoints.
    transfer_lock = Lock()
    transfer_directory = database.parent / (database.stem + "-vimeo")
    transfer_inventory = transfer_directory / "inventory.json"
    transfer_progress = database.with_name(database.stem + "-vimeo-progress.json")
    transfer_status = {"state": "idle"}
    try:
        saved = json.loads(transfer_progress.read_text(encoding="utf8"))
        if isinstance(saved, dict) and saved.get("state") in (
            "running", "waiting", "inventoried", "transferred", "rejected", "failed"
        ):
            transfer_status = saved
    except FileNotFoundError:
        if transfer_inventory.is_file():
            transfer_status = {"state": "inventoried"}
    except (ValueError, OSError):
        app.logger.warning("Could not read the saved Vimeo migration status")
    if transfer_status["state"] in ("running", "waiting"):
        transfer_status = {
            "state": "interrupted",
            "detail": "CuePorch restarted. Enter the Vimeo token again. Preview if no inventory is available.",
        }

    def update_transfer(state, uid, detail=None):
        nonlocal transfer_status
        status = dict(state=state, action=uid)
        if detail:
            status["detail"] = detail
        try:
            dump(transfer_progress, status)
        except OSError:
            app.logger.warning("Could not save the Vimeo migration status")
        transfer_status = status

    @app.route("/operator/migration")
    def migration_screen():
        return render_template("migration_screen.html")

    def transfer_snapshot(state):
        if state in ("inventoried", "transferred") or (state == "interrupted" and transfer_inventory.is_file()):
            return transfer_directory / "manifest.json" if state == "transferred" else transfer_inventory
        return None

    def migration_account():
        try:
            binding = json.loads((transfer_directory / "migration.json").read_text(encoding="utf8"))
            account = binding["account"]
            if binding["institution"] == institution and re.fullmatch(r"/users/[0-9]+", account):
                return account
        except (OSError, ValueError, TypeError, KeyError):
            pass
        return None

    def migration_account_form_snapshot(con, account):
        saved = library_registration.vimeo_account_form(con, account)
        return saved or dict(
            account=account, source=account + "/lead_capture_form", imported=False, settings=None,
            field_count=0, preset_name=None, revision=None, source_enabled=None, updated=None,
        )

    def vimeo_event_source(source_id):
        if not isinstance(source_id, str) or not re.fullmatch(r"[0-9]+", source_id):
            abort(422, "Choose an event from Move from Vimeo.")
        snapshot = transfer_snapshot(transfer_status["state"])
        account = migration_account()
        if snapshot and account:
            try:
                archives = json.loads(snapshot.read_text(encoding="utf8"))["live_event_archives"]
                if any(event["source_id"] == source_id for event in archives):
                    return account
            except (OSError, ValueError, TypeError, KeyError):
                pass
        abort(409, "Preview the Vimeo transfer again to load that event.")

    def vimeo_event_targets(con):
        return vimeo_event_series.event_targets(con, migration_account())

    def catalog_candidate(con, entry, current):
        if entry is None or entry.get("provider") != "vimeo":
            return None
        settings, _ = vimeo_privacy.target_settings(entry)
        if settings["visibility"] != "public":
            return None
        local = current.get(entry["id"])
        if local and local.get("source_id") == entry["source_id"]:
            video = library_privacy.playback(local)
            if video and (root / "objects" / video["sha256"]).is_file():
                candidate = vimeo_privacy.catalog_state(con, local)
                if candidate is not None:
                    return candidate
        return dict(state="unavailable", issue=None)

    def chapter_entries(work):
        chapters = work.get("chapters") or []
        if isinstance(chapters, dict):
            chapters = list(chapters.values())
        return [chapter for chapter in chapters if isinstance(chapter, dict)]

    def migration_source_index(data, account):
        index = {}

        def add(resource, source_id, uri, canonical=None):
            if source_id not in (None, "") and uri:
                key = str(source_id)
                index.setdefault((resource, key), (canonical or key, uri))

        for group in data.get("groups", []):
            if isinstance(group, dict):
                add("group", group.get("source_id"), group.get("uri"))
        for folder in data.get("folders", []):
            if isinstance(folder, dict):
                uri = folder.get("source_uri", "")
                add("folder", uri, uri)
                add("folder", folder.get("id"), uri, canonical=uri)
        for key, kind in (("showcases", "showcase"), ("channels", "channel")):
            for collection in data.get(key, []):
                if isinstance(collection, dict):
                    uri = collection.get("uri", "")
                    add(kind, collection.get("source_id"), uri)
                    add("form", collection.get("source_id"), uri)
                    for member in collection.get("source_members") or []:
                        add(kind + " video", member, uri)
        for work in data.get("works", []):
            if not isinstance(work, dict):
                continue
            source_id = work.get("source_id")
            uri = f"/videos/{source_id}"
            for resource in ("video", "video metadata", "review link", "public catalog link", "form"):
                add(resource, source_id, uri)
            for position, chapter in enumerate(chapter_entries(work), 1):
                chapter_id = chapter.get("uri") or f"{source_id}:chapter:{position}"
                add("chapter", chapter_id, chapter.get("uri") or uri)
            for version in work.get("version_recovery") or []:
                if not isinstance(version, dict):
                    continue
                version_uri = version.get("uri") or uri
                add("video version", version.get("uri"), version_uri)
                for track in version.get("text_tracks") or []:
                    if isinstance(track, dict):
                        add("version text track", track.get("uri"), track.get("uri") or version_uri)
            for track in work.get("audio_recovery") or []:
                if isinstance(track, dict):
                    add("version audio track", track.get("uri"),
                        track.get("uri") or track.get("version_uri") or uri)
        for event in data.get("live_event_archives", []):
            if not isinstance(event, dict):
                continue
            source_id = event.get("source_id")
            uri = f"/live_events/{source_id}"
            for resource in ("live event", "event registration", "event registrants", "form"):
                add(resource, source_id, uri)
            for recording in event.get("recordings") or []:
                if isinstance(recording, dict):
                    recording_id = recording.get("source_id")
                    recording_uri = f"/videos/{recording_id}"
                    add("event recording", recording_id, recording_uri)
                    add("event replay", recording_id, recording_uri)
                    add("form", recording_id, recording_uri)
        if account:
            numeric = account.rsplit("/", 1)[-1]
            add("analytics", numeric, account + "/analytics")
            add("workspace branding", numeric, account + "/branding")
            add("collaborator", numeric, account + "/team")
            add("form", numeric, account + "/lead_capture_form")
        return index

    def migration_source(con, data, account, resource, source_id, index=None):
        """Resolve an API-supplied identifier to its canonical saved source identity."""
        if not isinstance(source_id, str) or not source_id:
            return None
        index = index if index is not None else migration_source_index(data, account)
        resolved = index.get((resource, source_id))
        if resolved is None and not source_id.startswith("/"):
            resolved = index.get((resource, "/" + source_id))
        if resolved is not None:
            return resolved
        if resource == "event series" and account:
            if con.execute(
                "SELECT 1 FROM vimeo_event_series_cutover WHERE account=? AND source_id=?",
                (account, source_id),
            ).fetchone():
                return source_id, "/event_series/" + source_id
        return None

    def migration_source_uri(con, data, account, resource, source_id, index=None):
        resolved = migration_source(con, data, account, resource, source_id, index)
        return resolved[1] if resolved else None

    @app.get("/api/migration")
    def migration_status():
        staff()
        page = request.args.get("page", default=0, type=int)
        if "page" in request.args and page < 1:
            abort(400, "Choose a positive inventory page number.")
        status = dict(transfer_status)
        state = status["state"]
        snapshot = transfer_snapshot(state)
        if snapshot is not None:
            try:
                data = safe_json.loads(snapshot.read_text(encoding="utf8"))
                if not isinstance(data, dict):
                    raise ValueError("The migration snapshot is invalid.")
                showcases = data.get("showcases", [])
                channels = data.get("channels", [])
                if state == "transferred" and (showcases or channels):
                    with tx() as con:
                        targets = library_showcases.imported_collections(con)
                    for collection in showcases + channels:
                        uid, members = targets.get(collection["uri"], (None, []))
                        collection["target"] = uid
                        if uid and library_showcases.membership_complete(collection):
                            collection["destination_member_count"] = len(set(members).intersection(collection["members"]))
                live_events = data.get("live_event_archives", [])
                if live_events:
                    with tx() as con:
                        targets = vimeo_event_targets(con)
                        attachments = event_imported_replay.cutover_attachments(con, root, migration_account(), works)
                        for event in live_events:
                            if event["source_id"] in targets:
                                event["target"] = targets[event["source_id"]]
                            if state != "transferred":
                                continue
                            for recording in event["recordings"]:
                                uid = recording["work"]
                                local = works.get(uid)
                                if event.get("target"):
                                    recording["replays"] = attachments.get((event["target"], uid), [])
                                if local and library_privacy.playback(local) and not library_trash.hidden(con, "work", uid):
                                    recording["target"] = uid
                account = migration_account()
                source_groups = data.get("groups", [])
                if account:
                    with tx() as con:
                        status.update(source_account=account, event_series=vimeo_event_series.reconciliation(con, account),
                                      event_series_boundary=vimeo_event_series.BOUNDARY,
                                      account_form=migration_account_form_snapshot(con, account))
                        viewer_account = current_viewer(con, required=False)
                        vimeo_group_recreation.annotate(
                            con, account, source_groups,
                            viewer_account["id"] if viewer_account else None,
                            state == "transferred",
                        )
                        vimeo_cutover_disposition.annotate(
                            con, account, "group", source_groups)
                status.update(live_event_archives=live_events,
                              live_event_archives_issue=data.get("live_event_archives_issue"),
                              profile_available=bool(data.get("source_profile")))
                entries = data["works"]
                counts = Counter(work["disposition"] for work in entries)
                status.update(total=len(entries), counts=dict(counts),
                              metadata_incomplete=sum(bool(work.get("unavailable_metadata")) for work in entries),
                              review_inventory_incomplete=sum(review_inventory_incomplete(work) for work in entries),
                              transfer_incomplete=sum(bool(work.get("transfer_issues")) for work in entries))
                if page:
                    size = 100
                    pages = max(1, (len(entries) + size - 1) // size)
                    page = min(page, pages)
                    entries = entries[(page - 1) * size:page * size]
                    status.update(page=page, pages=pages)
                if state == "transferred":
                    if page:
                        with tx() as con:
                            current = {work["id"]: work for work in read_library_works()}
                            for entry in entries:
                                entry["catalog"] = catalog_candidate(con, entry, current)
                                if entry["id"] in current:
                                    entry["catalog_restore_revision"] = vimeo_privacy.catalog_restore_revision(con, entry["id"])
                    for entry in entries:
                        recovery = entry.get("version_recovery", [])
                        if not recovery:
                            continue
                        local = works.get(entry["id"], {})
                        source_versions = {
                            cut.get("source_version") for cut in [local, *local.get("versions_history", [])]
                            if any(file["format"] == "mp4" and file["role"] in ("original", "playback")
                                   for file in cut.get("files", []))
                        }
                        for receipt in recovery:
                            if (receipt["state"] == "owner_file_needed" and receipt.get("uri")
                                    and receipt["uri"] in source_versions):
                                receipt["state"] = "retained"
                status.update(works=entries, showcases=showcases, showcase_issue=data.get("showcase_issue"),
                              channels=channels, channel_issue=data.get("channel_issue"),
                              groups=data.get("groups", []), group_issue=data.get("group_issue"),
                              folders=data.get("folders", []), folder_issue=data.get("folder_issue"))
                if state == "transferred" and account:
                    try:
                        with tx() as con:
                            current = {work["id"]: work for work in read_library_works()}
                            report_rows = disposition_report_rows(con, data, current, account)
                        status["disposition_summary"] = vimeo_cutover_disposition.summarize(report_rows)
                    except (ValueError, KeyError, TypeError):
                        pass
            except (ValueError, OSError, KeyError) as error:
                app.logger.warning("Saved Vimeo migration status failed: %r", error)
                return dict(state="failed", detail="The saved inventory is unavailable. Preview the transfer again.")
        return private(status)

    @app.route("/api/migration/account-form", methods=["GET", "POST"])
    def migration_account_form():
        if request.method == "POST":
            actor = credential_owner()
        else:
            actor = None
            staff()
        account = migration_account()
        if not account:
            abort(409, "Preview the Vimeo account before importing its lead-capture form.")
        source = account + "/lead_capture_form"
        if request.method == "POST":
            document = library_registration.vimeo_form_document("account", source, None)
            with tx() as con:
                saved = library_registration.save_vimeo_account_form(
                    con, account, source, document["settings"], document["source_enabled"])
                try:
                    import unified_presets
                    unified_presets.sync_from_legacy(con, actor)
                except sqlite3.OperationalError:
                    pass
            return private(saved, 201)
        with tx() as con:
            saved = migration_account_form_snapshot(con, account)
        return private(saved)

    @app.post("/api/migration/event-series")
    def migration_event_series():
        staff()
        request.max_content_length = vimeo_event_series.MAX_BYTES
        account = migration_account()
        if not account:
            abort(409, "Run the Vimeo inventory before importing Event Series.")
        document = request.get_json(silent=True)
        if document is None:
            abort(422, "Choose a version 1 Vimeo Event Series inventory JSON file.")
        with tx() as con:
            vimeo_event_series.capture(con, account, document)
            vimeo_event_series.create_ready(con, account)
            response = app.make_response(dict(
                series=vimeo_event_series.reconciliation(con, account),
                boundary=vimeo_event_series.BOUNDARY,
            ))
        response.cache_control.private = True
        response.cache_control.no_store = True
        return response

    @app.post("/api/migration/event-series/discover")
    def migration_event_series_discover():
        from vimeo_transfer import Source

        staff()
        request.max_content_length = 16 * 1024
        account = migration_account()
        if not account:
            abort(409, "Run the Vimeo inventory before discovering Event Series.")
        body = request.get_json(silent=True)
        if body is None:
            body = {}
        if not isinstance(body, dict):
            abort(400, "Provide an Event Series discovery request.")
        token = body.get("token") or os.environ.get("VIMEO_ACCESS_TOKEN")
        if token is not None and not isinstance(token, str):
            abort(400, "Enter a Vimeo token as text.")
        if not simulation and not token:
            abort(400, "Supply the account owner's Vimeo token")
        try:
            source = Source(simulation, token)
        except ValueError as error:
            abort(400, str(error))
        discovered = vimeo_event_series.discover(source, account)
        if discovered["state"] == "available":
            with tx() as con:
                vimeo_event_series.capture(con, account, discovered["document"])
                vimeo_event_series.create_ready(con, account)
                current = vimeo_event_series.reconciliation(con, account)
        else:
            with tx() as con:
                current = vimeo_event_series.reconciliation(con, account)
        summary = {key: discovered[key] for key in (
            "state", "detail", "http_status", "series_count", "truncated", "issues")}
        return private(dict(discovery=summary, discovered=discovered["series"],
                            series=current, boundary=vimeo_event_series.BOUNDARY))

    @app.post("/api/migration/groups/<source_id>")
    def migration_group_draft(source_id):
        staff()
        body = request.get_json(silent=True)
        if not isinstance(body, dict) or body.get("confirm") != "create-private-draft":
            abort(400, "Confirm that CuePorch should create a private members-only group draft.")
        if transfer_status["state"] != "transferred":
            abort(409, "Transfer the group's inventoried videos before creating a private draft.")
        account = migration_account()
        snapshot = transfer_snapshot(transfer_status["state"])
        if not account or snapshot is None:
            abort(409, "Preview and transfer the Vimeo account before creating a group draft.")
        try:
            data = json.loads(snapshot.read_text(encoding="utf8"))
        except (OSError, ValueError):
            abort(409, "The saved inventory is unavailable. Preview the transfer again.")
        group = next((item for item in data.get("groups", [])
                      if isinstance(item, dict) and item.get("source_id") == source_id), None)
        if group is None:
            abort(404, "That group is not in the saved Vimeo inventory.")
        with tx() as con:
            viewer_account = current_viewer(con, required=False)
            if viewer_account is None:
                abort(409, "Sign in to Watch with the viewer account that should own the private draft.")
            result = vimeo_group_recreation.create(
                con, account, group, viewer_account,
                {work["id"]: work for work in read_library_works()})
        return private(result, 201 if result["created"] else 200)

    def record_migration_disposition(resource, source_id, body=None):
        actor = staff()
        if resource not in vimeo_cutover_disposition.RESOURCES:
            abort(404, "That cutover resource type has no manual disposition.")
        source_id = vimeo_cutover_disposition._source(resource, source_id)
        if not transfer_lock.acquire(blocking=False):
            abort(409, "Wait for the current migration operation to finish.")
        try:
            account = migration_account()
            snapshot = transfer_snapshot(transfer_status["state"])
            if not account or snapshot is None:
                abort(409, "Preview the Vimeo account before recording a manual follow-up.")
            try:
                data = json.loads(snapshot.read_text(encoding="utf8"))
            except (OSError, ValueError):
                abort(409, "The saved inventory is unavailable. Preview the transfer again.")
            with tx() as con:
                resolved = migration_source(con, data, account, resource, source_id)
                if resolved is None:
                    abort(404, "That resource is not in the saved Vimeo inventory.")
                canonical, source_uri = resolved
                if request.method == "DELETE":
                    result = vimeo_cutover_disposition.clear(
                        con, account, resource, canonical)
                else:
                    if not isinstance(body, dict):
                        abort(400, "Choose a manual disposition and enter a follow-up note.")
                    result = vimeo_cutover_disposition.save(
                        con, account, resource, canonical, source_uri,
                        body.get("disposition"), body.get("note"), actor)
            return private(result)
        finally:
            transfer_lock.release()

    @app.route("/api/migration/dispositions/<resource>/<path:source_id>", methods=["POST", "DELETE"])
    def migration_disposition(resource, source_id):
        body = request.get_json(silent=True) if request.method == "POST" else None
        return record_migration_disposition(resource, source_id, body)

    @app.route("/api/migration/dispositions/<resource>", methods=["POST", "DELETE"])
    def migration_disposition_identified(resource):
        """Identify the resource in the request body or query when its ID contains slashes."""
        body = request.get_json(silent=True) if request.method == "POST" else None
        source_id = body.get("source_id") if isinstance(body, dict) else None
        if not isinstance(source_id, str) or not source_id:
            source_id = request.args.get("source_id")
        return record_migration_disposition(resource, source_id, body)

    @app.get("/api/migration/profile")
    def migration_profile():
        staff()
        snapshot = transfer_snapshot(transfer_status["state"])
        if snapshot is None:
            abort(404)
        try:
            data = json.loads(snapshot.read_text(encoding="utf8"))
        except (OSError, ValueError):
            abort(404)
        profile = data.get("source_profile") if isinstance(data, dict) else None
        if not isinstance(profile, dict):
            abort(404)
        return private(profile)

    def recovery_summary(records):
        counts = Counter()
        for record in records or []:
            state = record.get("state") if isinstance(record, dict) else None
            counts[state if isinstance(state, str) and state else "unknown"] += 1
        return "; ".join(f"{state}={count}" for state, count in sorted(counts.items()))

    def review_inventory_incomplete(work):
        review = work.get("source_review", {})
        return review.get("state") == "unavailable" or bool(review.get("issues"))

    def reconciliation_row(con, entry, current):
        uid = entry["id"]
        local = current.get(uid)
        video = library_privacy.playback(local) if local else None
        if library_privacy.blocked(con, uid):
            media = "held"
        elif video and (root / "objects" / video["sha256"]).is_file():
            media = "playable"
        else:
            media = "missing"
        catalog = catalog_candidate(con, entry, current) or {}
        issues = ", ".join(issue["reason"] if "reason" in issue else f"HTTP {issue['http_status']}"
                           for issue in entry.get("transfer_issues", []))
        unavailable = [f"{name}: HTTP {code}" for name, code in sorted(entry.get("unavailable_metadata", {}).items())]
        if review_inventory_incomplete(entry):
            unavailable.append("Review links: see resource reconciliation")
        versions = entry.get("version_recovery") or []
        text_tracks = [
            track
            for version in versions
            if isinstance(version, dict)
            for track in (version.get("text_tracks") or [])
        ]
        retained = local or {}
        tracks = [f for f in retained.get("files", []) if f.get("role") == "caption"]
        provenances = [f.get("provenance") for f in tracks]
        # Unknown provenance is not inferred: generated_caption_tracks is empty when any caption lacks explicit provenance.
        generated_caption_tracks = "" if any(p is None for p in provenances) else str(sum(p == "TextFlowKit machine-generated" for p in provenances))
        caption_tracks = str(len(tracks))
        if tracks:
            caption_status = "captions retained"
        else:
            stored_caption_status = retained.get("caption_status") or entry.get("caption_status")
            if stored_caption_status:
                caption_status = stored_caption_status
            elif local:
                caption_status = "no captions retained"
            else:
                caption_status = "not transferred"
        hdr_status = entry.get("hdr_status")
        if local:
            hdr_status = local.get("hdr_status") or (
                "HDR ready" if library_privacy.hdr_playback(local) else "Not prepared"
            )
        values = (
            entry.get("source_id"), uid, entry.get("title"), entry.get("source_privacy"),
            entry.get("source_folder_path"), entry.get("disposition"), media,
            catalog.get("state"), issues, ", ".join(unavailable),
            recovery_summary(versions),
            recovery_summary(text_tracks),
            recovery_summary(entry.get("audio_recovery")),
            caption_tracks,
            generated_caption_tracks,
            caption_status,
            hdr_status,
        )
        return tuple(team_accounts.spreadsheet_cell(str(value or "")) for value in values)

    def resource_reconciliation_rows(con, data, current):
        def row(kind, source_id, title, target, state, detail="", *, source_collection="", destination_collection="",
                source_position="", destination_position="", destination_occurrence="", manual_disposition=""):
            return (kind, source_id, title, target, state, detail, source_collection, destination_collection,
                    source_position, destination_position, destination_occurrence, manual_disposition)

        def retained_playback(uid):
            video = library_privacy.playback(current[uid]) if uid in current else None
            return video and (root / "objects" / video["sha256"]).is_file()

        def playable(uid):
            return retained_playback(uid) and not library_privacy.blocked(con, uid)

        account = migration_account()
        group_targets = vimeo_group_recreation.targets(con, account)
        manual_dispositions = vimeo_cutover_disposition.records(
            con, account, "group")

        def recovery_row(kind, item, *, label, parent, target):
            state = item.get("state", "unknown").replace("_", " ")
            if state == "recovered":
                state = "recovered at transfer"
            return row(kind, item.get("uri", ""), label, "", state, item.get("issue", ""),
                       source_collection=parent, destination_collection=target)

        def track_label(track):
            return " ".join(value for value in (track.get("language"), track.get("kind")) if isinstance(value, str))

        for collection_type, issue in (("folder", "folder_issue"), ("showcase", "showcase_issue"),
                                       ("channel", "channel_issue"), ("group", "group_issue"),
                                       ("live event", "live_event_archives_issue")):
            if data.get(issue):
                yield row(collection_type, "", "", "", "inventory incomplete", data[issue])

        if account:
            numeric = account.rsplit("/", 1)[-1]
            profile = data.get("source_profile") if isinstance(data.get("source_profile"), dict) else {}
            yield row("workspace branding", numeric, profile.get("name") or "Vimeo workspace branding", "",
                      "requires manual recreation",
                      "Recreate the workspace name, logo, colors, and policy links in CuePorch settings.")
            try:
                analytics_count = con.execute("SELECT COUNT(*) FROM vimeo_analytics_snapshot").fetchone()[0]
            except sqlite3.OperationalError:
                analytics_count = 0
            yield row("analytics", numeric, "Vimeo analytics history", "",
                      "archived" if analytics_count else "owner export needed",
                      f"{analytics_count} archived Vimeo analytics reports." if analytics_count
                      else "Import an owner CSV or Vimeo API analytics report in Analytics.")
            yield row("collaborator", numeric, "Vimeo collaborators", "", "owner export needed",
                      "Import the owner-supplied Vimeo team roster CSV in Workspace team to invite collaborators.")
            account_form = library_registration.vimeo_account_form(con, account)
            yield row("form", numeric, "Vimeo account lead-capture form", "",
                      "configured locally" if account_form else "owner export needed",
                      (f"Imported owner-supplied definition with {account_form['field_count']} custom fields. "
                       f"Review consent text before applying registration preset '{account_form['preset_name']}'.")
                      if account_form else
                      "Import the owner-supplied Vimeo form definition in Move from Vimeo and review consent fields.")

        folders = {folder["id"] for folder in library_folders.visible_folders(con)}
        for folder in data.get("folders", []):
            target = folder["id"] if folder["id"] in folders else ""
            yield row("folder", folder.get("source_uri", ""), folder["path"], target,
                      "mapped" if target else "unmapped")

        targets = library_showcases.imported_collections(con)
        work_ids = {entry["source_id"]: entry["id"] for entry in data["works"]}
        source_ids = {uid: source_id for source_id, uid in work_ids.items()}
        for key, kind in (("showcases", "showcase"), ("channels", "channel")):
            for collection in data.get(key, []):
                target, members = targets.get(collection["uri"], ("", []))
                complete = library_showcases.membership_complete(collection)
                yield row(kind, collection["source_id"], collection["title"], target,
                          ("mapped" if target else "unmapped") if complete else "inventory incomplete",
                          " ".join(collection["issues"]))
                source_members = collection.get("source_members")
                exact_order = source_members is not None or not collection["missing"]
                if source_members is None:
                    source_members = [source_ids[uid] for uid in collection["members"] if uid in source_ids] + collection["missing"]
                positions = {uid: index for index, uid in enumerate(members, 1)}
                for index, source_id in enumerate(source_members, 1):
                    uid = work_ids.get(source_id)
                    detail = f"Vimeo {kind} {collection['source_id']}."
                    if exact_order:
                        detail += f" Source position {index}."
                    if uid is None:
                        state = "unmapped"
                        detail += " Outside the account inventory."
                    elif uid not in positions:
                        state = "missing from destination collection"
                    else:
                        state = "mapped" if playable(uid) else "destination media unavailable"
                        detail += f" Destination position {positions[uid]}."
                    title = current[uid]["title"] if uid in current else collection["title"]
                    yield row(kind + " video", source_id, title, uid if uid in positions else "", state, detail,
                              source_collection=collection["source_id"], destination_collection=target,
                              source_position=index if exact_order else "",
                              destination_position=positions.get(uid, ""))

        for group in data.get("groups", []):
            complete = group.get("membership_complete", False)
            target = group_targets.get(group["source_id"])
            manual = manual_dispositions.get(group["source_id"])
            manual_text = (f"{manual['disposition']}: {manual['note']}" if manual else "")
            if target and target["slug"]:
                definition = target["definition"]
                state = "mapped private draft"
                detail = (f"Private members-only CuePorch group {target['slug']}. "
                          "Source members, invitations and access rules were not copied.")
                detail += f" {target['video_count']} group videos are in the draft."
                if definition.get("missing"):
                    detail += " Outside the account inventory: " + ", ".join(definition["missing"]) + "."
                if definition.get("skipped_videos"):
                    detail += " Not added because they are unavailable to viewers: " + ", ".join(
                        definition["skipped_videos"]) + "."
                if group.get("source_member_count") is not None:
                    detail += f" Vimeo reports {group['source_member_count']} members."
                if group.get("issues"):
                    detail += " " + " ".join(group["issues"])
                yield row("group", group["source_id"], group["title"], target["destination"],
                          state, detail, source_collection=group["uri"],
                          manual_disposition=manual_text)
                continue
            if target:
                state = "private draft removed locally"
                detail = ("The saved private draft no longer exists. The source inventory and Vimeo group "
                          "are unchanged.")
            elif complete:
                state = "requires private draft"
                detail = ("CuePorch can create a private members-only draft from this complete video list. "
                          "It does not copy source members, invitations or access rules.")
            else:
                state = "inventory incomplete"
                detail = ("CuePorch will not create a private group from an incomplete video list. "
                          "Preview the group again after Vimeo returns the full list.")
            if group.get("source_member_count") is not None:
                detail += f" Vimeo reports {group['source_member_count']} members."
            if group.get("source_video_count") is not None:
                detail += f" Vimeo reports {group['source_video_count']} videos."
            if group.get("members"):
                detail += f" {len(group['members'])} group videos are in the account inventory."
            if group.get("missing"):
                detail += " Outside the account inventory: " + ", ".join(group["missing"]) + "."
            if group.get("issues"):
                detail += " " + " ".join(group["issues"])
            yield row("group", group["source_id"], group["title"], "",
                      state, detail, source_collection=group["uri"],
                      manual_disposition=manual_text)

        for series in vimeo_event_series.reconciliation(con, migration_account()):
            detail = f"{series['event_count']} listed source events. {series['detail']}"
            if series["missing"]:
                detail += " Unmapped Vimeo event IDs: " + ", ".join(series["missing"]) + "."
            yield row("event series", series["source_id"], series["title"], series["target"], series["state"], detail)

        event_targets = vimeo_event_targets(con)
        attachments = event_imported_replay.cutover_attachments(con, root, migration_account(), current)
        event_archives = dict(con.execute(
            "SELECT event, COUNT(*) FROM vimeo_event_registrant_history GROUP BY event"
        ))
        for event in data.get("live_event_archives", []):
            source_id = event["source_id"]
            target = event_targets.get(source_id, "")
            yield row("live event", source_id, event["title"], target, "mapped" if target else "requires manual mapping",
                      " ".join(event["issues"]))
            if event.get("registration_required") or event.get("registration_form"):
                active = target and library_registration.active(con, "event", target)
                yield row("event registration", source_id, event["title"], target,
                          "configured locally" if active else "requires manual setup",
                          "Review the local form against the owner-supplied Vimeo definition." if active else
                          "Load an owner-supplied form definition in Live Events and review its consent settings.")
            if event.get("registration_required") or event.get("registration_form") or target in event_archives:
                count = event_archives.get(target, 0)
                yield row("event registrants", source_id, event["title"], target,
                          "archived" if count else "owner export needed",
                          f"{count} historical rows across selected occurrences." if count
                          else "Import an owner CSV in the matching occurrence's Vimeo registration history.")
            for recording in event["recordings"]:
                work = recording["work"]
                library_work = work if playable(work) else ""
                detail = f"Vimeo event {source_id}. {recording.get('issue', '')}".strip()
                yield row("event recording", recording["source_id"], recording["title"], library_work,
                          "mapped" if library_work else "unmapped", detail)
                matches = attachments.get((target, work), [])
                if matches:
                    for match in matches:
                        yield row("event replay", recording["source_id"], recording["title"], work, match["state"],
                                  detail, source_collection=source_id, destination_collection=target,
                                  destination_occurrence=match["opens"])
                else:
                    state = "owner file or source access needed"
                    if library_work:
                        state = "requires manual attachment" if target else "requires event mapping"
                    yield row("event replay", recording["source_id"], recording["title"], library_work, state,
                              detail, source_collection=source_id, destination_collection=target)

        replacements = {(work, source): bool(enabled and expires > time.time())
                        for work, source, enabled, expires in con.execute(
            """SELECT migration.work, migration.source, link.enabled, link.expires
               FROM vimeo_review_replacement migration
               LEFT JOIN review_link link ON link.id=migration.link AND link.work=migration.work"""
        )}
        registration_counts = dict(con.execute("SELECT work, COUNT(*) FROM vimeo_registration_history GROUP BY work"))
        for work in data["works"]:
            uid, source_id = work["id"], work["source_id"]
            target = uid if uid in current else ""
            video_uri = "/videos/" + source_id
            media_state = "local playback ready" if retained_playback(uid) else "not playable"
            if library_privacy.blocked(con, uid):
                media_state = "held or withdrawn"
            yield row("video", source_id, work["title"], target, media_state, work.get("disposition", ""))
            catalog = catalog_candidate(con, work, current) or {}
            catalog_state = catalog.get("state", "unavailable")
            catalog_detail = (
                "Restore the public listing from the saved Vimeo sharing settings."
                if catalog_state in ("ready", "pending") else
                "Public listing is already managed locally." if catalog_state in ("existing", "local") else
                "No public listing is ready to restore." if catalog_state == "unavailable" else ""
            )
            yield row("public catalog link", source_id, work["title"], target, catalog_state, catalog_detail)
            for position, chapter in enumerate(chapter_entries(work), 1):
                chapter_id = chapter.get("uri") or f"{source_id}:chapter:{position}"
                chapter_detail = (f"Starts at {chapter['timecode']}." if chapter.get("timecode") else "")
                yield row("chapter", chapter_id, chapter.get("title") or f"Chapter {position}", target,
                          media_state, chapter_detail)
            if con.execute("SELECT 1 FROM viewer_form WHERE kind='video' AND subject=?", (uid,)).fetchone():
                active_form = library_registration.active(con, "video", uid)
                yield row("form", source_id, work["title"], uid,
                          "configured locally" if active_form else "requires manual setup",
                          "Review the local video registration form against the owner-supplied Vimeo definition.")
            for name, status in sorted(work.get("unavailable_metadata", {}).items()):
                yield row("video metadata", name, work["title"], target, "inventory incomplete",
                          f"Vimeo returned HTTP {status}.", source_collection=video_uri, destination_collection=target)

            for version in work.get("version_recovery", []):
                label = f"Version {version['number']}" if version.get("number") is not None else work["title"]
                yield recovery_row("video version", version, label=label, parent=video_uri, target=target)
                for track in version.get("text_tracks", []):
                    yield recovery_row("version text track", track, label=track_label(track),
                                       parent=version.get("uri") or video_uri, target=target)
            for track in work.get("audio_recovery", []):
                yield recovery_row("version audio track", track, label=track_label(track),
                                   parent=track.get("version_uri") or video_uri, target=target)

            review = work.get("source_review", {})
            if review.get("state") == "unavailable":
                detail = review.get("availability_issue") or "Check review access for the source account."
                yield row("review links", source_id, work["title"], "", "inventory incomplete", detail)
            for issue in review.get("issues", []):
                yield row("review link", source_id, "", "", "requires source review", issue["detail"],
                          source_position=issue["source_position"])
            for link in review.get("links", []):
                mapped = playable(uid) and replacements.get((uid, link["id"]))
                if mapped:
                    detail = ""
                elif not link["enabled"] or link["expires"] is None or link["expires"] <= time.time():
                    detail = "Review the source settings and create a new local link if still needed."
                else:
                    detail = "Review sharing in the Library and issue a new replacement link if needed."
                yield row("review link", source_id, link["name"], uid if mapped else "",
                          "mapped" if mapped else "unmapped", detail, source_position=link.get("source_position", ""))
            if count := registration_counts.get(uid):
                yield row("registration history", source_id, work["title"], uid, "archived",
                          f"{count} historical rows. Review the active registration form separately.")

    def annotated_resource_rows(con, data, current, account):
        cached = {}
        for source_row in resource_reconciliation_rows(con, data, current):
            row = list(source_row)
            if not row[11] and account:
                kind = row[0]
                if kind not in cached:
                    cached[kind] = vimeo_cutover_disposition.records(con, account, kind)
                manual = cached[kind].get(row[1])
                if manual:
                    row[11] = f"{manual['disposition']}: {manual['note']}"
            yield tuple(row)

    def disposition_report_rows(con, data, current, account):
        index = migration_source_index(data, account)
        manual_cache = {}
        report = []
        for row in annotated_resource_rows(con, data, current, account):
            kind, source_id, title, target, state, detail = row[:6]
            manual = None
            if account:
                if kind not in manual_cache:
                    manual_cache[kind] = vimeo_cutover_disposition.records(con, account, kind)
                manual = manual_cache[kind].get(source_id)
            report.append(dict(
                resource=kind,
                source_id=source_id,
                title=title,
                source_uri=migration_source_uri(con, data, account, kind, source_id, index) or "",
                destination_id=target,
                state=state,
                category=vimeo_cutover_disposition.category(kind, state, target, manual),
                manual_disposition=row[11],
                detail=detail,
            ))
        return report

    @app.get("/api/migration/dispositions.csv")
    @app.get("/api/migration/dispositions.json")
    def migration_disposition_report():
        staff()
        if not transfer_lock.acquire(blocking=False):
            abort(409, "Wait for the current migration operation to finish.")
        try:
            if transfer_status["state"] != "transferred":
                abort(409, "Transfer the Vimeo inventory privately first.")
            try:
                snapshot = transfer_snapshot("transferred")
                data = json.loads(snapshot.read_text(encoding="utf8"))
            except (OSError, ValueError, KeyError, TypeError):
                abort(409, "The saved transfer inventory is unavailable.")
            account = migration_account()
            if not account:
                abort(409, "Preview the Vimeo account before exporting a disposition report.")
            resource = request.args.get("resource")
            category = request.args.get("category")
            if resource is not None and resource not in vimeo_cutover_disposition.RESOURCES:
                abort(422, "Choose a supported cutover resource.")
            if category is not None and category not in vimeo_cutover_disposition.CATEGORIES:
                abort(422, "Choose a supported disposition category.")
            with tx() as con:
                current = {work["id"]: work for work in read_library_works()}
                rows = disposition_report_rows(con, data, current, account)
            if resource is not None:
                rows = [row for row in rows if row["resource"] == resource]
            if category is not None:
                rows = [row for row in rows if row["category"] == category]
            summary = vimeo_cutover_disposition.summarize(rows)
            if request.path.endswith(".json"):
                return private(dict(account=account, filters=dict(resource=resource, category=category),
                                    summary=summary, rows=rows))
            buf = io.StringIO(newline="")
            writer = csv.writer(buf)
            writer.writerow(["resource", "source_id", "title", "source_uri", "destination_id", "state",
                             "category", "manual_disposition", "detail"])
            for row in rows:
                writer.writerow(team_accounts.spreadsheet_cell(str(row[key] or ""))
                                for key in ("resource", "source_id", "title", "source_uri",
                                            "destination_id", "state", "category",
                                            "manual_disposition", "detail"))
            return private(Response(
                buf.getvalue(),
                mimetype="text/csv",
                headers={"Content-Disposition":
                         'attachment; filename="cueporch-vimeo-disposition-report.csv"'},
            ))
        finally:
            transfer_lock.release()

    @app.get("/api/migration/reconciliation.csv")
    @app.get("/api/migration/resources.csv")
    def migration_reconciliation_csv():
        staff()
        if not transfer_lock.acquire(blocking=False):
            abort(409, "Wait for the current migration operation to finish.")
        try:
            if transfer_status["state"] != "transferred":
                abort(409, "Transfer the Vimeo inventory privately first.")
            try:
                snapshot = transfer_snapshot("transferred")
                data = json.loads(snapshot.read_text(encoding="utf8"))
                entries = data["works"]
            except (OSError, ValueError, KeyError, TypeError):
                abort(409, "The saved transfer inventory is unavailable.")

            buf = io.StringIO(newline="")
            writer = csv.writer(buf)
            resources = request.path.endswith("/resources.csv")
            if resources:
                writer.writerow(["resource", "source_id", "title", "destination_id", "state", "detail",
                                 "source_collection_id", "destination_collection_id",
                                 "source_position", "destination_position", "destination_occurrence_utc",
                                 "manual_disposition"])
            else:
                writer.writerow([
                    "source_id", "work_id", "title", "source_visibility", "source_folder",
                    "transfer_result", "destination_media", "public_catalog", "media_issues",
                    "unavailable_source_metadata",
                    "version_recovery", "text_track_recovery", "audio_recovery",
                    "caption_tracks", "generated_caption_tracks", "caption_status", "hdr_viewing",
                ])
            with tx() as con:
                current = {work["id"]: work for work in read_library_works()}
                if resources:
                    for row in annotated_resource_rows(con, data, current, migration_account()):
                        writer.writerow(team_accounts.spreadsheet_cell(str(value or "")) for value in row)
                else:
                    writer.writerows(reconciliation_row(con, entry, current) for entry in entries)
            name = "resources" if resources else "reconciliation"
            return private(Response(
                buf.getvalue(),
                mimetype="text/csv",
                headers={"Content-Disposition": f"attachment; filename=cueporch-vimeo-{name}.csv"},
            ))
        finally:
            transfer_lock.release()

    @app.post("/api/migration/public-catalog")
    @app.delete("/api/migration/public-catalog")
    def migration_public_catalog():
        staff()
        body = request.get_json()
        undo = request.method == "DELETE"
        revisions = body.get("revisions") if undo and isinstance(body, dict) else None
        if undo and (not isinstance(revisions, dict) or any(
            not isinstance(revision, str) or not re.fullmatch(r"[0-9a-f]{32}", revision)
            for revision in revisions.values()
        )):
            abort(400, "Select current migration listing revisions.")
        if not isinstance(body, dict):
            abort(400, "Select works to update.")
        requested = list(revisions) if undo else body.get("works")
        if (not isinstance(requested, list) or not 1 <= len(requested) <= 100
                or any(not isinstance(uid, str) or not uid for uid in requested)
                or len(set(requested)) != len(requested)):
            abort(400, "Select between one and 100 distinct works.")
        if not transfer_lock.acquire(blocking=False):
            abort(409, "Wait for the current migration operation to finish.")
        try:
            if transfer_status["state"] != "transferred":
                abort(409, "Transfer the Vimeo inventory privately first.")
            try:
                snapshot = transfer_snapshot("transferred")
                entries = {entry["id"]: entry for entry in json.loads(snapshot.read_text(encoding="utf8"))["works"]}
            except (OSError, ValueError, KeyError, TypeError):
                abort(409, "The saved transfer inventory is unavailable.")
            with tx() as con:
                current = {work["id"]: work for work in read_library_works()}
                if undo:
                    items = []
                    for uid in requested:
                        state = "skipped"
                        if uid in entries and uid in current and revisions[uid] == vimeo_privacy.catalog_restore_revision(con, uid):
                            library_privacy.apply_settings(con, action, current[uid], library_privacy.DEFAULTS, None)
                            state = "private"
                        items.append(dict(work=uid, state=state))
                    return private(dict(items=items))
                for uid in requested:
                    candidate = catalog_candidate(con, entries.get(uid), current)
                    if candidate and candidate["state"] == "ready":
                        work = current[uid]
                        settings, _ = vimeo_privacy.target_settings(work)
                        enforce_sharing(con, settings=settings, prior=library_privacy.DEFAULTS, work=uid)
                        library_privacy.apply_settings(
                            con, action, work, settings, None, source=vimeo_privacy.CATALOG_RESTORE,
                        )
                library_privacy.apply_pending(con)
                items = []
                for uid in requested:
                    candidate = catalog_candidate(con, entries.get(uid), current)
                    items.append(dict(work=uid, state=candidate["state"] if candidate else "unavailable"))
            return private(dict(items=items))
        finally:
            transfer_lock.release()

    def caption_work_with_policy(work, collection, *, actor=None, member=None):
        return auto_caption_work(tx, work, collection, actor=actor, member=member)

    @app.post("/api/migration")
    def begin_transfer():
        from vimeo_transfer import InsufficientSpace, Source, SourceFailure, migrate

        caption_actor = staff()
        member_row = team_member()
        caption_member = member_row["id"] if member_row else None
        body = request.get_json()
        if not isinstance(body, dict):
            abort(400, "Provide a migration request.")
        dry = body.get("dry_run")
        if type(dry) is not bool:
            abort(400)
        token = body.get("token") or os.environ.get("VIMEO_ACCESS_TOKEN")
        if token is not None and not isinstance(token, str):
            abort(400, "Enter a Vimeo token as text.")
        if not simulation and not token:
            abort(400, "Supply the account owner's Vimeo token")
        if not dry and not transfer_inventory.is_file():
            abort(409, "Preview the source inventory before transfer")
        if not transfer_lock.acquire(blocking=False):
            abort(409, "A transfer is already running")
        try:
            source = Source(simulation, token)
            uid = secrets.token_urlsafe(18)
            with tx() as con:
                if not dry:
                    action(con, uid, "migration", {"institution": institution})
            update_transfer("running", uid)

            def track(processed, total):
                nonlocal transfer_status
                transfer_status = dict(state="running", action=uid, processed=processed, total=total)

            def worker():
                try:
                    if not dry:
                        while True:
                            with tx() as con:
                                state = con.execute(
                                    "SELECT status FROM action WHERE id=?", (uid,)
                                ).fetchone()[0]
                            if state == "rejected":
                                update_transfer("rejected", uid)
                                return
                            if state == "eligible":
                                break
                            if transfer_status["state"] != "waiting":
                                update_transfer("waiting", uid)
                            time.sleep(0.5)
                    if transfer_status["state"] != "running":
                        update_transfer("running", uid)
                    migrate(
                        institution,
                        transfer_directory,
                        source,
                        dry,
                        progress=track,
                        captioner=lambda item, folder: caption_work_with_policy(
                            item, folder, actor=caption_actor, member=caption_member
                        ),
                    )
                    filename = "inventory.json" if dry else "manifest.json"
                    data = json.loads(
                        (transfer_directory / filename).read_text(encoding="utf8")
                    )
                    if not dry:
                        from catalog import merge_collection

                        works.update(merge_collection(transfer_directory, root))
                        with tx() as con:
                            library_showcases.import_showcases(
                                con, data.get("showcases", []) + data.get("channels", []), transfer_directory,
                            )
                            library_folders.import_source_folders(con, data.get("folders", []), data["works"])
                            team_brand_kits.import_vimeo_logos(con, root, data["works"])
                            review_feedback.import_vimeo_editorial_status(con, data["works"], works)
                            audience_comments.import_vimeo_viewer_comments(con, data["works"], action)
                        if os.environ.get("CUEPORCH_PEERTUBE_ORIGIN"):
                            with tx() as con:
                                for item in data["works"]:
                                    if any(
                                        f["role"] in ("original", "playback")
                                        for f in item["files"]
                                    ):
                                        merged = works[item["id"]]
                                        prior = con.execute(
                                            "SELECT want_public,scheduled,kind FROM publication_job WHERE work=? ORDER BY rowid DESC LIMIT 1",
                                            (item["id"],),
                                        ).fetchone()
                                        permitted = merged.get("source_privacy") in (
                                            "public",
                                            "anybody",
                                        ) and merged.get("source_embed_policy") in (
                                            "public",
                                            "anywhere",
                                        )
                                        library_worker.enqueue(
                                            con,
                                            merged,
                                            bool(prior and prior[0] and permitted and not library_privacy.manages_sharing(con, item["id"])),
                                            prior[1] if prior else 0,
                                            prior[2] if prior else "work",
                                        )
                    update_transfer("inventoried" if dry else "transferred", uid)
                except SourceFailure as exc:
                    detail = {
                        401: "Vimeo rejected the token. Enter an active owner token and retry.",
                        403: "Vimeo denied access. Check the token's scopes and account permissions.",
                        404: "Vimeo could not find the requested source. Check the account and preview again.",
                        429: "Vimeo asked CuePorch to slow down. Wait before resuming the transfer.",
                    }.get(exc.status, "Check the source and retry from your saved progress.")
                    update_transfer("failed", uid, f"Source HTTP {exc.status}. {detail}")
                except InsufficientSpace:
                    update_transfer("failed", uid, "Destination storage is full. Free space and retry the transfer.")
                except OSError as exc:
                    if getattr(exc, "errno", None) == errno.ENOSPC:
                        update_transfer("failed", uid, "Destination storage is full. Free space and retry the transfer.")
                    else:
                        update_transfer("failed", uid, type(exc).__name__ + ". Retry from the source inventory.")
                except (ValueError, KeyError) as exc:
                    update_transfer("failed", uid, type(exc).__name__ + ". Retry from the source inventory.")
                finally:
                    transfer_lock.release()

            Thread(target=worker, daemon=True).start()
        except BaseException:
            transfer_lock.release()
            raise
        return {"action": uid}, 202

    @app.post("/api/station-packages")
    def ingest_station():
        from civiccast_destination import unpack
        from catalog import merge_collection

        station_key = os.environ.get("CUEPORCH_STATION_KEY")
        if not station_key or not hmac.compare_digest(
            bearer().encode(), station_key.encode()
        ):
            abort(403)
        if not os.environ.get("CUEPORCH_PEERTUBE_ORIGIN"):
            abort(503, "Configure PeerTube before sending station packages")
        if request.mimetype != "application/zip":
            abort(415)
        kind = request.args.get("kind", "work")
        if kind not in ("meeting", "work"):
            abort(400)
        public = request.args.get("public", "false")
        if public not in ("true", "false"):
            abort(400)
        request.max_content_length = int(
            os.environ.get("CUEPORCH_MAX_UPLOAD_BYTES", str(8 * 1024**3))
        )
        with tempfile.TemporaryDirectory(dir=database.parent) as tmp:
            folder = Path(tmp)
            package = folder / "handoff.zip"
            with package.open("wb") as f:
                shutil.copyfileobj(request.stream, f, 1024 * 1024)
            try:
                staged, work = unpack(package, folder, institution, public == "true")
            except (KeyError, ValueError, zipfile.BadZipFile):
                abort(422, "Invalid package or checksum")
            want_public = public == "true"
            with tx() as con:
                # Check viewing rights before touching the stored source metadata or delivery queue.
                try:
                    library_worker.check_delivery_rights(con, work, want_public)
                except ValueError as exc:
                    abort(409, str(exc))
                new_work = work["id"] not in works
                works.update(merge_collection(staged, root))
                if new_work:
                    create_upload_review(con, works[work["id"]])
                job = library_worker.enqueue(con, works[work["id"]], want_public, kind=kind)
        return {"work": work["id"], "job": job, "status_url": "/api/delivery"}, 202

    @app.get("/submit")
    def submission_form():
        return render_template("submission_form.html", brand=workspace_brand())

    @app.post("/api/submissions")
    def submit():
        from catalog import build_intake, merge_collection
        from media_tools import prepare_screening

        creator = os.environ.get("CUEPORCH_CREATOR_KEY", "")
        if not creator or not hmac.compare_digest(bearer().encode(), creator.encode()):
            abort(403)
        request.max_content_length = int(
            os.environ.get("CUEPORCH_MAX_UPLOAD_BYTES", str(8 * 1024**3))
        )
        title = request.form.get("title", "").strip()
        master = request.files.get("master")
        if not title or not master:
            abort(400)
        terms = request.form.get("terms", "private")
        if terms not in ("private", "public"):
            abort(400)
        try:
            scheduled = float(request.form.get("scheduled", "0"))
            if not math.isfinite(scheduled) or scheduled < 0:
                raise ValueError()
        except ValueError:
            abort(400, "Invalid publication time")
        uid = str(uuid.uuid4())
        with tempfile.TemporaryDirectory(dir=database.parent) as tmp:
            folder = Path(tmp)
            entries = []
            for field, role, allowed in [
                ("master", "original", {"mp4", "mov", "webm", "mkv"}),
                ("caption", "caption", {"vtt"}),
                ("poster", "poster", {"png", "jpg", "jpeg"}),
            ]:
                file = request.files.get(field)
                if not file or not file.filename:
                    continue
                fmt = Path(file.filename).suffix.lower().lstrip(".")
                if fmt not in allowed:
                    abort(400)
                name = field + "." + fmt
                file.save(folder / name)
                entry = dict(role=role, path=name, format=fmt)
                if role == "caption":
                    entry.update(language="en", provenance="creator supplied")
                entries.append(entry)
            master_entry = next(item for item in entries if item["role"] == "original")
            if terms == "private":
                try:
                    prepare_screening(
                        folder / master_entry["path"], folder / "screening.mp4"
                    )
                except ValueError:
                    abort(422, "Unable to prepare the screening copy")
                entries.append(
                    dict(
                        role="playback",
                        path="screening.mp4",
                        format="mp4",
                        provenance="screening derivative",
                    )
                )
            staged = build_intake(
                folder,
                institution,
                uid,
                title,
                entries,
                dict(
                    credits=request.form.get("credits"),
                    description=request.form.get("description"),
                    source_privacy=terms,
                    source_embed_policy="anywhere" if terms == "public" else "private",
                ),
            )
            incoming = json.loads(
                (staged / "manifest.json").read_text(encoding="utf8")
            )["works"][0]
            from cueporch import dump

            submitted = [incoming]
            trailer = request.files.get("trailer")
            if trailer and trailer.filename:
                trailer_format = Path(trailer.filename).suffix.lower().lstrip(".")
                if trailer_format not in ("mp4", "mov", "webm", "mkv"):
                    abort(400, "Unsupported trailer format")
                trailer_folder = folder / "trailer"
                trailer_folder.mkdir()
                trailer_path = trailer_folder / ("trailer." + trailer_format)
                trailer.save(trailer_path)
                public_trailer = request.form.get("public_trailer") == "on"
                trailer_collection = build_intake(
                    trailer_folder,
                    institution,
                    uid + "-trailer",
                    title + " (trailer)",
                    [
                        dict(
                            role="playback",
                            path=trailer_path.name,
                            format=trailer_format,
                        )
                    ],
                    dict(
                        related_work=incoming["id"],
                        source_privacy="public" if public_trailer else "private",
                        source_embed_policy="anywhere" if public_trailer else "private",
                    ),
                )
                merge_collection(trailer_collection, staged)
                submitted.extend(
                    json.loads(
                        (trailer_collection / "manifest.json").read_text(
                            encoding="utf8"
                        )
                    )["works"]
                )
            caption_work_with_policy(incoming, staged, actor="creator", member=None)
            dump(
                staged / "manifest.json",
                dict(schema=1, institution=institution, works=submitted),
            )
            updated = merge_collection(staged, root)
            works.update(updated)
        with tx() as con:
            for work in submitted:
                create_upload_review(con, updated[work["id"]])
            status = "received"
            job = (
                library_worker.enqueue(con, updated[incoming["id"]], terms == "public", scheduled)
                if os.environ.get("CUEPORCH_PEERTUBE_ORIGIN")
                else None
            )
            trailer_job = None
            if len(submitted) > 1 and os.environ.get("CUEPORCH_PEERTUBE_ORIGIN"):
                trailer_job = library_worker.enqueue(
                    con, updated[submitted[1]["id"]], public_trailer, scheduled
                )
        return {
            "work": incoming["id"],
            "action": uid,
            "status": status,
            "delivery": job,
            "trailer_delivery": trailer_job,
        }, 201

    @app.get("/api/policy")
    def policies():
        staff()
        with tx(write=False) as con:
            values = dict(con.execute("SELECT step,required FROM policy"))
        return {step: bool(values.get(step)) for step in STEPS}

    @app.put("/api/policy/<step>")
    def policy(step):
        staff()
        required = request.json.get("required")
        if step not in STEPS or type(required) is not bool:
            abort(400)
        with tx() as con:
            con.execute("INSERT OR REPLACE INTO policy VALUES(?,?)", (step, required))
            if required:
                con.execute(
                    """UPDATE action SET status='waiting',decision=NULL WHERE step=? AND decision='automatic'
                    AND EXISTS(SELECT 1 FROM publication_job j WHERE action.id=j.id||'-'||action.step
                    AND j.status IN ('queued','waiting'))""",
                    (step,),
                )
                if step in ("caption", "translation"):
                    con.execute("""UPDATE action SET status='waiting',decision=NULL
                        WHERE step=? AND decision='automatic' AND id IN (
                            SELECT id FROM caption_job WHERE state='queued')""", (step,))
                if step == "translation":
                    con.execute("""UPDATE action SET status='waiting',decision=NULL
                        WHERE step=? AND decision='automatic' AND id IN (
                            SELECT id FROM live_series_translation WHERE state='queued')""", (step,))
                if step in library_ai_drafts.FEATURES:
                    con.execute("""UPDATE action SET status='waiting',decision=NULL
                        WHERE step=? AND decision='automatic' AND id IN (
                            SELECT id FROM library_ai_draft WHERE state='queued')""", (step,))
                if step == studio_scripts.STEP:
                    con.execute("""UPDATE action SET status='waiting',decision=NULL
                        WHERE step=? AND decision='automatic' AND id IN (
                            SELECT id FROM studio_script_job WHERE state='queued')""", (step,))
                if step == "publication":
                    con.execute("""UPDATE action SET status='waiting',decision=NULL
                        WHERE step=? AND decision='automatic' AND id IN (
                            SELECT id FROM social_publication WHERE state='queued' AND final_sent=0
                            AND (provider<>'youtube' OR (probe=0 AND offset=0)))""", (step,))
                    con.execute("""UPDATE action SET status='waiting',decision=NULL
                        WHERE step=? AND decision='automatic' AND id IN (
                            SELECT job FROM library_hubspot_media WHERE state='queued' AND operation='publish' AND create_attempted=0)""", (step,))
                if step == event_hubspot_outbound.STEP:
                    con.execute("""UPDATE action SET status='waiting',decision=NULL
                        WHERE step=? AND decision='automatic' AND id IN (
                            SELECT id FROM live_event_hubspot_delivery WHERE state='queued'
                            UNION SELECT id FROM library_mailchimp_form_delivery WHERE state='queued'
                            UNION SELECT id FROM library_constant_contact_form_delivery WHERE state='queued' AND write_started=0
                            UNION SELECT id FROM library_campaign_monitor_form_delivery WHERE state='queued' AND write_started=0
                            UNION SELECT id FROM library_keap_form_delivery WHERE state='queued' AND write_started=0
                            UNION SELECT id FROM library_salesforce_form_delivery WHERE state='queued'
                            UNION SELECT id FROM library_hubspot_form_delivery WHERE state='queued'
                            UNION SELECT id FROM library_marketo_form_delivery WHERE state='queued'
                            UNION SELECT id FROM live_event_contact_delivery WHERE state='queued')""", (step,))
                if step == event_hubspot_engagement.STEP:
                    con.execute("""UPDATE action SET status='waiting',decision=NULL
                        WHERE step=? AND decision='automatic' AND id IN (
                            SELECT id FROM live_event_hubspot_engagement_job WHERE state='queued'
                            UNION SELECT action FROM library_hubspot_media_event WHERE state='queued'
                            UNION SELECT id FROM live_event_mailchimp_engagement WHERE state='queued' AND write_started=0
                            UNION SELECT id FROM live_event_marketo_engagement WHERE state='queued' AND write_started=0
                            UNION SELECT id FROM live_event_salesforce_engagement WHERE state='queued'
                            UNION SELECT id FROM library_salesforce_video_report WHERE state='queued')""", (step,))
            if not required:
                con.execute(
                    "UPDATE action SET status='eligible',decision='automatic' WHERE step=? AND status='waiting'",
                    (step,),
                )
                if step == audience_comments.STEP:
                    community_analytics.publish_approved(con)
            apply_routes(con)
        return {"required": required}

    @app.put("/api/actions/<uid>")
    def enqueue(uid):
        staff()
        with tx() as con:
            status = action(con, uid, request.json["step"], request.json["payload"])
        return {"status": status}

    @app.get("/api/actions")
    def waiting():
        staff()
        with tx(write=False) as con:
            return [
                {key: row[key] for key in row.keys() if row[key] is not None}
                for row in con.execute(
                    """SELECT action.id, step, payload, COALESCE(c.body, v.body) AS comment_body, COALESCE(a.name, v.author) AS comment_author
                       FROM action
                       LEFT JOIN audience_comment c ON c.approval = action.id
                       LEFT JOIN audience_account a ON a.id = c.account
                       LEFT JOIN vimeo_viewer_comment v ON v.approval = action.id
                       WHERE action.status = 'waiting'
                         AND (
                           v.id IS NULL
                           OR (
                             COALESCE(v.removed, 0) <> 1
                             AND COALESCE(v.source_listed, 1) <> 0
                             AND COALESCE(v.source_public, 1) <> 0
                           )
                         )
                       ORDER BY action.created"""
                )
            ]

    @app.get("/api/actions/<uid>")
    def get_action(uid):
        staff()
        with tx(write=False) as con:
            row = con.execute("SELECT * FROM action WHERE id=?", (uid,)).fetchone()
            if not row:
                abort(404)
            return dict(row)

    @app.post("/api/actions/<uid>/decision")
    def decide(uid):
        actor = staff()
        decision = request.json.get("decision")
        if decision not in ("approve", "reject"):
            abort(400)
        with tx() as con:
            changed = con.execute(
                "UPDATE action SET status=?,decision=?,actor=? WHERE id=? AND status='waiting'",
                (
                    "eligible" if decision == "approve" else "rejected",
                    decision,
                    actor,
                    uid,
                ),
            ).rowcount
            if not changed:
                abort(409)
            if decision == "approve" and uid.startswith(audience_comments.APPROVAL_PREFIX):
                community_analytics.publish_approved(con, uid)
            apply_routes(con)
        return "", 204

    @app.get("/operator/exhibitions")
    def exhibitions():
        return render_template("exhibitions.html")

    @app.get("/api/screening-copies")
    def screening_copies():
        staff()
        catalog = read_manifest()
        with tx(write=False) as con:
            deleted = {
                row[0]
                for row in con.execute(
                    "SELECT item FROM library_deleted_item WHERE kind='work'"
                )
            }
            titles = dict(con.execute("SELECT work,title FROM library_title"))
        return [
            dict(work=w["id"], version=f["sha256"], title=titles.get(w["id"], w["title"]))
            for w in catalog["works"]
            if w["id"] not in deleted
            for f in w["files"]
            if f["role"] == "playback" and f["format"] == "mp4"
        ]

    @app.get("/api/grants")
    def list_grants():
        staff()
        with tx() as con:
            return [
                dict(row)
                for row in con.execute("""SELECT g.id,g.work,g.origin,g.starts,g.ends,g.audience,
                g.agreement,g.version,g.revoked,a.status,EXISTS(SELECT 1 FROM case_hold h WHERE h.work=g.work AND h.active=1) AS suspended
                FROM grant_access g JOIN action a USING(id) ORDER BY g.starts DESC""")
            ]

    @app.post("/api/grants")
    def grant():
        staff()
        data = request.json
        work = works.get(data.get("work"))
        if not work:
            abort(404)
        version = data.get("version")
        if not any(
            f["role"] == "playback" and f["format"] == "mp4" and f["sha256"] == version
            for f in work["files"]
        ):
            abort(400, "Grant requires a designated playback derivative")
        origin = data.get("origin", "")
        parts = urlsplit(origin)
        if (
            not parts.hostname
            or parts.scheme not in ("http", "https")
            or parts.path
            or parts.query
            or parts.fragment
            or parts.username
            or parts.password
            or (
                parts.scheme == "http"
                and parts.hostname not in ("127.0.0.1", "localhost")
            )
        ):
            abort(400)
        if not all(
            isinstance(data.get(k), str) and data[k].strip()
            for k in ("agreement", "audience")
        ):
            abort(400)
        if (
            not all(
                type(data.get(k)) in (int, float) and math.isfinite(data[k])
                for k in ("starts", "ends")
            )
            or not data["starts"] < data["ends"]
        ):
            abort(400)
        uid = secrets.token_urlsafe(20)
        secret = secrets.token_urlsafe(32)
        with tx() as con:
            if library_trash.hidden(con, "work", work["id"]):
                abort(404)
            state = action(con, uid, "grant", data)
            con.execute(
                "INSERT INTO grant_access VALUES(?,?,?,?,?,?,?,?,?,0)",
                (
                    uid,
                    work["id"],
                    origin,
                    data["starts"],
                    data["ends"],
                    data["agreement"],
                    data["audience"],
                    version,
                    digest(secret),
                ),
            )
        return {"id": uid, "exhibitor_secret": secret, "status": state}, 201

    @app.delete("/api/grants/<uid>")
    def revoke(uid):
        staff()
        with tx() as con:
            if not con.execute(
                "UPDATE grant_access SET revoked=1 WHERE id=?", (uid,)
            ).rowcount:
                abort(404)
        return "", 204

    def active(con, uid):
        now = time.time()
        row = con.execute(
            """SELECT grant_access.* FROM grant_access JOIN action USING(id)
        WHERE id=? AND revoked=0 AND starts<=? AND ends>? AND status='eligible'
        AND NOT EXISTS(SELECT 1 FROM case_hold h WHERE h.work=grant_access.work AND h.active=1)
        AND NOT EXISTS(SELECT 1 FROM library_deleted_item d WHERE d.kind='work' AND d.item=grant_access.work)""",
            (uid, now, now),
        ).fetchone()
        if not row or library_protected_media.managed(con, row['work']):
            abort(403)
        return row

    @app.post("/api/grants/<uid>/session")
    def session(uid):
        with tx() as con:
            row = active(con, uid)
            if not hmac.compare_digest(row["secret_hash"], digest(bearer())):
                abort(403)
            token = secrets.token_urlsafe(32)
            duration = works[row["work"]].get("duration_seconds") or 4 * 3600
            expires = min(time.time() + max(300, duration + 300), row["ends"])
            con.execute(
                "DELETE FROM screening_session WHERE expires<=?", (time.time(),)
            )
            con.execute(
                "INSERT INTO screening_session VALUES(?,?,?)",
                (digest(token), uid, expires),
            )
        return {"embed": "/screen/" + token, "expires": expires}

    @app.get("/screen/<token>")
    @app.get("/screen/<token>/media")
    @app.get("/screen/<token>/status")
    @app.get("/screen/<token>/caption/<int:track_index>")
    def screening(token, track_index=None):
        with tx() as con:
            session = con.execute(
                "SELECT grant_id,expires FROM screening_session WHERE token_hash=? AND expires>?",
                (digest(token), time.time()),
            ).fetchone()
            if not session:
                abort(403)
            grant = active(con, session[0])
            from library_privacy import can_view_region
            if not can_view_region(con, grant["work"], trusted_proxies):
                abort(403)
            if request.path == "/screen/" + token:
                title = library_actions.title_for(con, works[grant["work"]])
        versions = [
            works[grant["work"]],
            *works[grant["work"]].get("versions_history", []),
        ]
        selected = next(
            (
                v
                for v in versions
                if any(f["sha256"] == grant["version"] for f in v["files"])
            ),
            None,
        )
        if selected is None:
            abort(403)
        tracks = library_languages.tracks_for(works[grant["work"]], selected)
        if request.path.endswith("/status") or track_index is not None:
            ref = urlsplit(request.referrer or "")
            if ref.path != "/screen/" + token or ref.netloc != request.host:
                abort(403)
            if track_index is None:
                return {
                    "remaining": max(
                        0, min(session["expires"], grant["ends"]) - time.time()
                    )
                }
            if track_index >= len(tracks):
                abort(404)
            return Response(
                (root / "objects" / tracks[track_index]["sha256"]).read_bytes(),
                mimetype="text/vtt",
            )
        if request.path.endswith("/media"):
            if (
                urlsplit(request.referrer or "").path != "/screen/" + token
                or urlsplit(request.referrer or "").netloc != request.host
            ):
                abort(403)
            file = root / "objects" / grant["version"]
            size = file.stat().st_size
            ranges = request.range
            if ranges:
                span = ranges.range_for_length(size)
                if span is None:
                    abort(416)
                first, stop = span
            else:
                first, stop = 0, size

            def chunks():
                with file.open("rb") as stream:
                    stream.seek(first)
                    remaining = stop - first
                    while remaining:
                        with tx() as con:
                            allowed = con.execute(
                                """SELECT 1 FROM screening_session s JOIN grant_access g
                            ON g.id=s.grant_id WHERE s.token_hash=? AND g.revoked=0 AND s.expires>? AND g.ends>?
                            AND NOT EXISTS(SELECT 1 FROM case_hold h WHERE h.work=g.work AND h.active=1)
                            AND NOT EXISTS(SELECT 1 FROM library_deleted_item d WHERE d.kind='work' AND d.item=g.work)""",
                                (digest(token), time.time(), time.time()),
                            ).fetchone()
                        if not allowed:
                            return
                        chunk = stream.read(min(65536, remaining))
                        if not chunk:
                            return
                        remaining -= len(chunk)
                        yield chunk

            response = Response(
                stream_with_context(chunks()),
                status=206 if ranges else 200,
                mimetype="video/mp4",
            )
            response.headers["Accept-Ranges"] = "bytes"
            response.headers["Content-Length"] = str(stop - first)
            if ranges:
                response.headers["Content-Range"] = f"bytes {first}-{stop - 1}/{size}"
            response = media_bandwidth.measure(response, tx, grant["work"])
        else:
            referring = urlsplit(request.referrer or "")
            if f"{referring.scheme}://{referring.netloc}" != grant["origin"]:
                abort(403)
            page = render_template(
                "screening.html",
                title=title,
                src=request.path + "/media",
                base=request.path,
                tracks=tracks,
                remaining=max(0, min(session["expires"], grant["ends"]) - time.time()),
            )
            response = app.make_response(page)
        response.headers["Content-Security-Policy"] = (
            "frame-ancestors " + grant["origin"]
        )
        return response

    @app.put("/api/routes/<kind>/<slug>")
    def configure_route(kind, slug):
        staff()
        if kind not in ("work", "channel", "meeting") or not re.fullmatch(
            r"[A-Za-z0-9_-]{1,128}", slug
        ):
            abort(400)
        data = request.json
        dest = data.get("destination", "")
        parts = urlsplit(dest)
        if (
            parts.username
            or parts.password
            or not parts.hostname
            or (
                parts.scheme != "https"
                and not (
                    parts.scheme == "http"
                    and parts.hostname in ("localhost", "127.0.0.1")
                )
            )
            or not re.fullmatch(
                r"/(?:videos/embed/[A-Za-z0-9-]+|api/public/embed-player/(?:asset|channel)/[A-Za-z0-9_-]+)",
                parts.path,
            )
            or parts.query
            or parts.fragment
        ):
            abort(400, "Expected a PeerTube or CivicCast player URL")
        if not data.get("public_authorized") is True:
            abort(400, "Public routes require explicit public viewing rights")
        revision = data.get("revision")
        if not isinstance(revision, str) or not revision:
            abort(400)
        step = "replay" if kind == "meeting" else "publication"
        with tx() as con:
            enforce_sharing(con, feature="outbound", settings=library_privacy.DEFAULTS | {"visibility": "public"},
                            work=slug)
            if ((data.get("public_record") is not True and creator_private_mode.restricted(con, slug))
                    or library_peer_handoff.get(con, slug)
                    or library_privacy.region_managed(con, slug)
                    or library_protected_media.managed(con, slug)):
                abort(409, "This library video uses CuePorch-managed viewer links.")
            if (
                library_trash.hidden(con, "work", slug)
                or con.execute(
                    """SELECT 1 FROM route r JOIN library_deleted_item d ON d.kind='work' AND d.item=r.slug
                   WHERE r.destination=?""",
                    (dest,),
                ).fetchone()
            ):
                abort(404)
            key = digest(json.dumps([kind, slug, revision]))
            previous = con.execute(
                "SELECT status FROM action WHERE id=?", (key,)
            ).fetchone()
            state = action(con, key, step, data)
            if state == "rejected":
                abort(409)
            if not previous:
                con.execute(
                    "INSERT OR REPLACE INTO pending_route VALUES(?,?,?)",
                    (kind, slug, key),
                )
            apply_routes(con)
        return {"action": key, "status": state}

    @app.route("/watch/<kind>/<slug>", methods=["GET", "POST"])
    @app.route("/embed/<kind>/<slug>", methods=["GET", "POST"], endpoint="embed_watch")
    def watch(kind, slug):
        embed = request.path.startswith("/embed/")
        if kind == "work":
            frame = request.headers.get("Sec-Fetch-Dest") in ("iframe", "frame")
            local = local_watch(slug, embed, frame)
            if local is not None:
                return local
        search_metadata = None
        with tx() as con:
            if (creator_private_mode.restricted(con, slug) or library_peer_handoff.get(con, slug)
                    or library_privacy.region_managed(con, slug)
                    or library_protected_media.managed(con, slug)):
                abort(404)
            row = con.execute(
                """SELECT * FROM route WHERE kind=? AND slug=?
                   AND NOT EXISTS (SELECT 1 FROM library_deleted_item d WHERE d.kind='work' AND d.item=route.slug)""",
                (kind, slug),
            ).fetchone()
            creator = creator_profiles.for_work(con, slug) if row and kind == "work" and not embed else None
            if row and kind in ("work", "meeting") and not embed and request.method in ("GET", "HEAD"):
                retained = works.get(slug) if kind == "work" else None
                notice = content_rating.screening_notice(
                    row["description"] or row["slug"], viewing_preferences(con),
                    library_details.details_for(con, retained) if retained else {},
                )
                if notice is not None:
                    return notice
            indexable = bool(row and not embed and not library_privacy.blocked(con, slug)
                             and library_privacy.unrestricted_for_search(con, slug))
            if indexable:
                search_metadata = public_search_metadata.metadata(
                    network_runtime.public_origin(team_origin), url_for("watch", kind=kind, slug=slug),
                    row["description"] or slug,
                )
        if not row:
            abort(404)
        if request.method == "POST":
            abort(405)
        if embed:
            return redirect(library_embed.peertube_address(row["destination"], request.args), code=302)
        response = library_discovery.no_store(render_template(
            "watch.html",
            title=row["description"] or row["slug"],
            url=row["destination"],
            slug=slug, save_kind=kind if kind in ("work", "meeting") else None, save_slug=slug,
            creator=creator, search_metadata=search_metadata,
        ))
        if not indexable:
            response.headers["X-Robots-Tag"] = "noindex, nofollow"
        return response

    @app.get("/support")
    def support():
        return render_template(
            "support.html",
            work=request.args.get("work", ""),
            contact=os.environ.get(
                "CUEPORCH_SUPPORT_CONTACT", "Institutional support inbox"
            ),
            hours=os.environ.get("CUEPORCH_SUPPORT_HOURS", ""),
            escalation=os.environ.get("CUEPORCH_ESCALATION_CONTACT", ""),
            recovery=os.environ.get("CUEPORCH_RECOVERY_CONTACT", ""),
        )

    @app.post("/api/works/<work>/complaints")
    def complaint(work):
        if work not in works:
            abort(404)
        details = request.json.get("details", "").strip()
        if not details:
            abort(400)
        uid = secrets.token_urlsafe(20)
        token = secrets.token_urlsafe(32)
        with tx() as con:
            con.execute(
                "INSERT INTO complaint VALUES(?,?,?)", (uid, work, digest(token))
            )
            con.execute(
                "INSERT INTO case_event(case_id,kind,details,actor,at) VALUES(?,?,?,?,?)",
                (uid, "notice", details, "reporter", time.time()),
            )
        return {"case": uid, "case_key": token}, 201

    @app.get("/api/cases")
    def inbox():
        staff()
        with tx() as con:
            return [
                dict(row)
                for row in con.execute(
                    "SELECT id,work FROM complaint ORDER BY rowid DESC"
                )
            ]

    @app.route("/api/cases/<uid>", methods=["GET", "POST"])
    def case(uid):
        with tx() as con:
            row = con.execute("SELECT * FROM complaint WHERE id=?", (uid,)).fetchone()
            if not row:
                abort(404)
            operator_access = operator_name(con)
            if not operator_access and not hmac.compare_digest(
                row["secret_hash"], digest(bearer())
            ):
                abort(403)
            if request.method == "GET":
                events = [
                    dict(e)
                    for e in con.execute(
                        "SELECT kind,details,actor,at FROM case_event WHERE case_id=? ORDER BY id",
                        (uid,),
                    )
                ]
                return {"work": row["work"], "events": events}
            kind = request.json.get("kind")
            details = request.json.get("details", "").strip()
            if (
                kind
                not in (
                    ("decision", "restoration", "context")
                    if operator_access
                    else ("appeal", "context")
                )
                or not details
            ):
                abort(400)
            if operator_access and (
                kind == "restoration"
                or (
                    kind == "decision"
                    and request.json.get("suspend_screenings") is True
                )
            ):
                change = secrets.token_urlsafe(20)
                active_hold = kind == "decision"
                action(
                    con,
                    change,
                    "moderation" if active_hold else "restoration",
                    {"case": uid, "work": row["work"], "reason": details},
                )
                con.execute(
                    "INSERT INTO case_change VALUES(?,?,?,?)",
                    (change, uid, row["work"], active_hold),
                )
                apply_routes(con)
            con.execute(
                "INSERT INTO case_event(case_id,kind,details,actor,at) VALUES(?,?,?,?,?)",
                (uid, kind, details, operator_access or "reporter", time.time()),
            )
        return "", 204

    manifest_lock = Lock()
    manifest_cache = {"sig": None, "data": manifest}

    def read_manifest():
        manifest_path = root / "manifest.json"
        stat = manifest_path.stat()
        sig = (stat.st_mtime_ns, stat.st_size)
        with manifest_lock:
            if manifest_cache["sig"] == sig and manifest_cache["data"] is not None:
                return manifest_cache["data"]
            loaded = json.loads(manifest_path.read_text(encoding="utf8"))
            manifest_cache["sig"] = sig
            manifest_cache["data"] = loaded
            works.clear()
            works.update({work["id"]: work for work in loaded["works"]})
            return loaded

    def read_library_works():
        return list(read_manifest()["works"])

    workspace_capacity.register(app, tx, root, team_origin, operator_name, team_member, read_library_works)

    def public_listing(con, item=None):
        return library_discovery.listing(con, read_library_works, library_actions.title_for, vimeo_privacy.permits, item)

    viewing_preferences, current_viewer = audience_accounts.register(
        app, tx, os.environ.get("CUEPORCH_PUBLIC_URL", ""), operator, public_listing, action, staff,
        team_accounts.current,
    )
    def recommendation_viewer(con):
        if secure_site(team_origin, required=False) is not None:
            return current_viewer(con, required=False)

    library_discovery.register(app, tx, staff, public_listing, root, institution, viewing_preferences,
                               lambda con: team_sharing_policy.public_search_allowed(con, team_origin), team_origin)
    agent_ready.register(app, tx, public_listing, institution, team_origin)
    protection = library_protected_media.ProtectedMedia(tx, root, database, operator, team_origin)
    authorize_editor, team_works, can_edit = team_accounts.register(
        app, tx, team_origin, operator, workspace_brand, operator_name, read_library_works,
        library_actions.title_for, root, public_listing, library_discovery.entry_payload, sharing_access,
        social_publication.remove_member, protection, viewing_preferences, action, enforce_sharing,
    )
    if not server or not configured_origin:
        # The desktop grant API stays off a configured public server. The
        # server registration mounts the separate account-grant surface.
        organization_access.register(app, tx, team_origin, root,
                                     library_actions.title_for, team_accounts.current,
                                     team_works)
    if server:
        organization.register_server(
            app, tx, configured_origin, root, team_accounts.current,
            workspace_brand, same_origin, library_actions.title_for, team_works,
        )
    workspace_activity.register(app, tx, team_origin, team_member, operator_name, team_works,
                                library_actions.title_for)
    library_folders.register(app, tx, staff, action, read_library_works, enforce_sharing)
    library_folder_privacy.register(app, tx, staff, action, read_library_works, sharing_access, enforce_sharing,
                                    team_actor=folder_privacy_actor)
    library_trash.register(app, tx, staff, read_library_works)
    def remember_work(work):
        works[work["id"]] = work
        with manifest_lock:
            manifest_cache["sig"] = None

    start_editor, start_file_links, start_ai_drafts, replace_video = library_actions.register(
        app, tx, staff, credential_owner, read_library_works, root, remember_work, vimeo_privacy.permits, action, operator,
        authorize_editor, operator_name, enforce_sharing, team_origin, ai_actor, protection,
        team_member, recommendation_viewer,
    )
    premiere_link.register(app, tx, team_origin, staff, team_member, sharing_access, operator_keys, root,
                           read_library_works, library_actions.title_for, replace_video)
    analytics_reports.register(app, tx, staff, read_library_works)
    vimeo_analytics_history.register(app, tx, staff, read_library_works, simulation)
    hubspot = workspace_oauth.Connection(hubspot_crm.oauth_config(), tx, operator)
    mailchimp = workspace_oauth.Connection(mailchimp_crm.OAUTH, tx, operator)
    constant_contact = workspace_oauth.Connection(constant_contact_crm.OAUTH, tx, operator)
    campaign_monitor = campaign_monitor_crm.CampaignMonitorConnection(tx, operator)
    keap = keap_crm.KeapConnection(tx, operator)
    salesforce = salesforce_crm.SalesforceConnection(tx, operator)
    def active_mailchimp_form(con, kind, uid, include_title=False):
        if kind == "showcase":
            library_showcases.get_showcase(con, uid)
        elif kind == "video":
            item = next((i for i in read_library_works() if i.get("id") == uid), None)
            if item is None:
                abort(404)
            if item.get("asset_type", "video") != "video":
                abort(404)
            if library_privacy.blocked(con, uid):
                abort(404)
        else:
            abort(404)
        form = library_registration.active(con, kind, uid)
        if kind == "video" and include_title and form:
            from catalog import video_version_key
            return dict(
                form,
                salesforce_title=library_actions.title_for(con,item),
                salesforce_version=video_version_key(item),
                salesforce_duration=item.get("duration_seconds"),
                salesforce_first_due=library_salesforce_video_engagement.first_report_at(item)
            )
        return form

    def active_salesforce_form(con, kind, uid):
        if kind != "video":
            abort(404)
        return active_mailchimp_form(con, kind, uid, include_title=True)
    app.extensions["mailchimp_form_consent"] = library_mailchimp_forms.Consent(mailchimp, action, operator)
    library_mailchimp_forms.register_routes(app, tx, staff, team_origin, mailchimp, active_mailchimp_form)
    app.extensions["stop_mailchimp_forms"] = library_mailchimp_forms.start(app, tx, database, mailchimp, active_mailchimp_form)
    app.extensions["constant_contact_form_consent"] = library_list_registration.Consent(constant_contact, action, operator)
    library_list_registration.register_routes(app, tx, staff, team_origin, constant_contact, active_mailchimp_form)
    app.extensions["stop_constant_contact_forms"] = library_list_registration.start(app, tx, database, constant_contact, active_mailchimp_form)
    app.extensions["campaign_monitor_form_consent"] = library_list_registration.Consent(campaign_monitor, action, operator, provider=library_list_registration.CAMPAIGN_MONITOR)
    library_list_registration.register_routes(app, tx, staff, team_origin, campaign_monitor, active_mailchimp_form, provider=library_list_registration.CAMPAIGN_MONITOR)
    app.extensions["stop_campaign_monitor_forms"] = library_list_registration.start(app, tx, database, campaign_monitor, active_mailchimp_form, provider=library_list_registration.CAMPAIGN_MONITOR)
    app.extensions["keap_form_consent"] = library_list_registration.Consent(keap, action, operator, provider=library_list_registration.KEAP)
    library_list_registration.register_routes(app, tx, staff, team_origin, keap, active_mailchimp_form, provider=library_list_registration.KEAP)
    app.extensions["stop_keap_forms"] = library_list_registration.start(app, tx, database, keap, active_mailchimp_form, provider=library_list_registration.KEAP)
    app.extensions["salesforce_form_consent"] = library_list_registration.Consent(salesforce, action, operator, provider=library_list_registration.SALESFORCE)
    library_list_registration.register_routes(app, tx, staff, team_origin, salesforce, active_salesforce_form, provider=library_list_registration.SALESFORCE)
    app.extensions["stop_salesforce_forms"] = library_list_registration.start(app, tx, database, salesforce, active_salesforce_form, provider=library_list_registration.SALESFORCE)
    marketo = marketo_crm.configured_connection()
    marketo_forms = library_list_registration.MarketoFormConnection(marketo, operator)
    with tx() as con:
        library_list_registration.reconcile_marketo_credentials(con, marketo_forms)
    for provider, connection in ((library_list_registration.HUBSPOT, hubspot),
                                 (library_list_registration.MARKETO, marketo_forms)):
        app.extensions[f"{provider.key}_form_consent"] = library_list_registration.Consent(
            connection, action, operator, provider=provider)
        library_list_registration.register_routes(app, tx, staff, team_origin, connection,
                                                  active_mailchimp_form, provider=provider)
        app.extensions[f"stop_{provider.key}_forms"] = library_list_registration.start(
            app, tx, database, connection, active_mailchimp_form, provider=provider)
    hubspot_origins = library_hubspot_media_events.configured_origins()
    youtube_live_connection = youtube_live.WorkspaceConnection(tx, operator, sharing_access)
    facebook_live_connection = facebook_live.PageLiveConnection(tx, operator, sharing_access)
    facebook_profile_live_connection = facebook_live.ProfileLiveConnection(tx, operator, sharing_access)
    linkedin_live_connection = linkedin_live.LiveConnection(tx, operator, sharing_access)
    linkedin_member_live_connection = linkedin_live.ProfileLiveConnection(tx, operator, sharing_access)
    library_events.register(app, tx, live_actor, credential_owner, action, database, os.environ.get("CUEPORCH_PUBLIC_URL", ""),
                            operator, root, read_library_works, institution, remember_work, sharing_access, enforce_sharing,
                            ai_actor, hubspot, marketo=marketo, mailchimp=mailchimp, salesforce=salesforce,
                            youtube_live_connection=youtube_live_connection, facebook_live_connection=facebook_live_connection,
                            facebook_profile_live_connection=facebook_profile_live_connection,
                            linkedin_live_connection=linkedin_live_connection,
                            linkedin_member_live_connection=linkedin_member_live_connection,
                            vimeo_event_source=vimeo_event_source,
                            vimeo_series_ready=vimeo_event_series.create_ready)
    event_series_pages.register(app, tx, live_actor, action, operator, enforce_sharing, team_origin)
    event_series_translation.register(app, tx, ai_actor, action)
    event_api.register(app, tx, team_origin, credential_owner)
    organization_live_analytics.register(app, tx, team_origin, credential_owner, staff, operator)
    app.extensions["stop_event_webhooks"] = event_webhooks.register(app, tx, team_origin, credential_owner, database)

    def questions_enabled(con):
        return team_ai_policy.viewer_questions(con)

    library_showcases.register(
        app, tx, staff, credential_owner, read_library_works, library_actions.title_for, root, operator,
        vimeo_privacy.permits, os.environ.get("CUEPORCH_PUBLIC_URL", ""), questions_enabled, viewing_preferences,
        team_origin, operator_name, team_member, can_edit, action,
    )
    import_video = library_upload.register(
        app, tx, staff, team_contributor, action, root, database, institution, remember_work, enforce_sharing,
        signing_key=operator,
    )
    adobe_express.register(app, tx, team_origin, staff, operator_name, read_library_works, root, import_video,
                           enforce_sharing, sharing_access)
    publishing = library_integrations.register(app, tx, staff, operator, team_origin, import_video, database,
                                               sharing_access, hubspot, mailchimp,
                                               constant_contact=constant_contact, campaign_monitor=campaign_monitor, keap=keap, salesforce=salesforce,
                                               credential_owner=credential_owner, marketo=marketo,
                                               youtube_live_connection=youtube_live_connection, facebook_live_connection=facebook_live_connection,
                                               facebook_profile_live_connection=facebook_profile_live_connection,
                                               linkedin_live_connection=linkedin_live_connection,
                                               linkedin_member_live_connection=linkedin_member_live_connection)
    app.extensions["stop_hubspot_media_bridge"] = library_hubspot_bridge.register(app, tx, database, team_origin, staff, action, hubspot, read_library_works, library_actions.title_for, vimeo_privacy.permits, enforce_sharing, credential_owner=credential_owner, hubspot_origins=hubspot_origins)
    social_publication.register(app, tx, database, root, team_origin, publishing, read_library_works,
                                library_actions.title_for, operator_name, team_member, authorize_editor,
                                can_edit, action, sharing_access, enforce_sharing)
    social_metrics.register(app, tx, team_origin, publishing, read_library_works, library_actions.title_for,
                            operator_name, authorize_editor, team_member)
    def folder_slack_access(con, folder):
        member = team_member(con)
        if member:
            if member["role"] in team_accounts.MANAGERS:
                return member["id"], False
            if member["role"] in team_accounts.CONTRIBUTORS and any(
                row["id"] == folder for row in team_accounts.editable_folders(con, member["id"])
            ):
                return member["id"], True
        elif operator_name(con):
            return None, False
        abort(403)

    def folder_slack_membership(con):
        return team_accounts.current(con, secure_site(team_origin))

    def folder_slack_authorize(con, context):
        if not context.get("member"):
            return
        member = folder_slack_membership(con)
        if not member or member["id"] != context["member"]:
            abort(403)
        if member["role"] in team_accounts.MANAGERS:
            return
        if member["role"] not in team_accounts.CONTRIBUTORS or not any(
            row["id"] == context["folder"] for row in team_accounts.editable_folders(con, member["id"])
        ):
            abort(403)

    def folder_slack_contributor_folders(con):
        member = team_member(con)
        if not member or member["role"] not in team_accounts.CONTRIBUTORS:
            abort(403)
        return team_accounts.editable_folders(con, member["id"])

    app.extensions["stop_folder_slack"] = folder_slack.register(
        app, tx, team_origin, operator, database, folder_slack_access,
        folder_slack_membership, folder_slack_authorize, folder_slack_contributor_folders, public_listing,
    )
    vimeo_privacy.register(app, tx, staff, action, read_library_works, enforce_sharing)
    def protected_playback_owner(con):
        actor = operator_name(con)
        if not actor or not team_accounts.ownership(con, actor)["can_transfer"]:
            abort(403, "Protected playback requires the workspace Owner or installation operator.")

    local_watch = library_privacy.register(
        app, tx, staff, action, read_library_works, root, library_actions.title_for, operator,
        vimeo_privacy.permits, library_details.details_for, creator_profiles.for_work,
        operator_name, authorize_editor, sharing_access, enforce_sharing, viewing_preferences, team_origin,
        questions_enabled,
        hubspot=hubspot,
        hubspot_origins=hubspot_origins,
        current_viewer=current_viewer, protected_owner=protected_playback_owner, protection=protection,
        editor_actor=lambda con: team_accounts.actor_id(team_member(con)),
        team_member=team_member,
    )
    unified_presets.register(
        app, tx, staff, credential_owner, team_origin, enforce_sharing,
        read_library_works, action,
    )

    @app.get("/media/poster/<uid>", endpoint="media_poster")
    def media_poster(uid):
        with tx(write=False) as con:
            manifest_works = {item["id"]: item for item in read_library_works()}
            work = manifest_works.get(uid)
            if work is None:
                abort(404)
            deleted = con.execute(
                "SELECT 1 FROM library_deleted_item WHERE kind='work' AND item=?", (uid,)
            ).fetchone()
            held = con.execute(
                "SELECT 1 FROM case_hold WHERE work=? AND active=1", (uid,)
            ).fetchone()
            if deleted or held:
                abort(404)
            is_public = ("work", uid) in public_listing(con, ("work", uid))
            if not is_public:
                authorized = bool(operator_name(con, touch=False))
                if not authorized:
                    secure = secure_site(team_origin, required=False)
                    if secure is not None:
                        member = team_accounts.current(con, secure, touch=False)
                        authorized = bool(member and can_edit(con, member, uid))
                if not authorized:
                    abort(404)
            digest = library_thumbnail.selected_thumbnail(con, work)
        if not digest:
            abort(404)
        path = root / "objects" / digest
        if not path.is_file() or not (media_type := library_thumbnail.thumbnail_type(path)):
            abort(404)
        response = send_file(path, mimetype=media_type, conditional=False)
        response.cache_control.no_store = True
        if not is_public:
            response.cache_control.private = True
        response.headers["X-Content-Type-Options"] = "nosniff"
        return response

    @app.get("/api/library/header")
    def library_header():
        staff()
        with tx(write=False) as con:
            rows = con.execute(
                "SELECT CASE "
                "WHEN m.name IS NULL OR trim(m.name) = '' "
                "OR lower(trim(m.name)) = lower(m.email) "
                "THEN 'Member' "
                "ELSE trim(m.name) END AS safe_name, "
                "COUNT(*) OVER () AS total "
                "FROM team_member m "
                f"WHERE {team_accounts.active_member_condition('m')} "
                "ORDER BY safe_name COLLATE NOCASE, m.id "
                "LIMIT 5"
            ).fetchall()
        names = [row["safe_name"] for row in rows]
        total = rows[0]["total"] if rows else 0
        return dict(members=names, total=total), 200, {"Cache-Control": "private, no-store"}

    @app.get("/api/library/page", endpoint="library_page")
    @app.get("/api/library")
    def library():
        actor = staff()
        data = read_library_works()
        with tx(write=False) as con:
            jobs = con.execute(
                "SELECT j.work,j.status,j.remote,j.error,r.kind AS route_kind FROM publication_job j LEFT JOIN route r ON r.slug=j.work AND r.kind=j.kind ORDER BY j.rowid"
            ).fetchall()
            placement = dict(con.execute("SELECT work,folder FROM library_placement"))
            visibility = {}
            for row in con.execute("SELECT work,settings FROM library_privacy"):
                settings = library_privacy.decode_settings(row["settings"])
                visibility[row["work"]] = settings["visibility"] if settings is not None else "private"
            protected = {row[0] for row in con.execute("SELECT slug FROM route WHERE public_record=1")}
            local_delivery = {row[0] for row in con.execute(
                "SELECT work FROM library_privacy UNION SELECT work FROM library_privacy_change "
                "UNION SELECT work FROM library_peer_handoff"
            )}
            deleted = {
                row[0]
                for row in con.execute(
                    "SELECT item FROM library_deleted_item WHERE kind='work'"
                )
            }
            starred = {
                row[0]
                for row in con.execute(
                    "SELECT item FROM library_star WHERE kind='work' AND actor=?",
                    (actor,),
                )
            }
            titles = {
                row["work"]: row for row in con.execute("SELECT * FROM library_title")
            }
            queue = {
                row[0]
                for row in con.execute(
                    "SELECT work FROM library_watch_later WHERE actor=?", (actor,)
                )
            }
            thumbnails = {
                row[0]: row[1]
                for row in con.execute("SELECT work, object FROM library_thumbnail")
            }
            transcodes = {
                row[0]: row[1]
                for row in con.execute("SELECT work, status FROM library_upload_transcode")
            }
        latest = {r["work"]: dict(r) for r in jobs}

        def title(w):
            return titles[w["id"]]["title"] if w["id"] in titles else w["title"]

        def modified(w):
            change = titles[w["id"]]["changed"] if w["id"] in titles else None
            return max(filter(None, (
                datetime.fromtimestamp(change, timezone.utc).isoformat() if change is not None else None,
                w.get("library_version_changed"),
                w.get("source_modified_time"),
            )), default=None)

        def work_visibility(w):
            return visibility.get(w["id"]) if w["id"] not in protected else None

        def label_privacy(w):
            return work_visibility(w) or w.get("source_privacy") or "Unknown"

        def serialize(w):
            return dict(
                id=w["id"],
                asset_type=w.get("asset_type", "video"),
                title=title(w),
                folder=placement.get(w["id"]),
                watch_later=w["id"] in queue,
                title_sync_error=bool(titles[w["id"]]["error"])
                if w["id"] in titles
                else False,
                source_privacy=w.get("source_privacy"),
                vimeo_source=w["provider"] == "vimeo",
                editable_privacy=w["id"] not in protected and library_privacy.editable(w),
                visibility=work_visibility(w),
                duration_seconds=w.get("duration_seconds"),
                duration_label=format_duration(w.get("duration_seconds")),
                transcode_status=transcodes.get(w["id"]) or w.get("transcode_status"),
                poster_url=(
                    url_for("media_poster", uid=w["id"])
                    if (
                        w["id"] in thumbnails
                        or any(f.get("role") == "poster" for f in w.get("files") or [])
                        or isinstance(w.get("poster"), str) and w.get("poster")
                    )
                    else None
                ),
                creator=w.get("source_creator"),
                source_cut=video_version_key(w) if w.get("asset_type") == "image" else None,
                stock_asset=(
                    {k: v for k, v in w["stock_asset"].items() if k != "permission_note"}
                    if isinstance(w.get("stock_asset"), dict)
                    else None
                ),
                added_at=w.get("library_added_at"),
                modified_at=modified(w),
                version_count=1 + len(w.get("versions_history", [])),
                starred=w["id"] in starred,
                source=w["source_url"],
                quality=w["disposition"],
                exceptions=w.get("transfer_issues", []),
                public_eligible=w.get("source_privacy") in ("public", "anybody")
                and w.get("source_embed_policy") in ("anywhere", "public")
                and w["id"] not in local_delivery,
                delivery=latest.get(w["id"]),
            )
        visible = [work for work in data if work["id"] not in deleted]
        if request.endpoint == "library_page":
            return private(library_listing.page(
                visible, request.args, title, modified, label_privacy, serialize, placement, starred, queue,
            ))
        return [serialize(work) for work in visible]

    @app.get("/api/embed-map.csv")
    def embed_map():
        staff()
        data = read_manifest()
        with tx(write=False) as con:
            creator_private = creator_private_mode.restricted_works(con)
            routes = {
                r["slug"]: r["kind"]
                for r in con.execute(
                    """SELECT kind,slug FROM route WHERE NOT EXISTS
                       (SELECT 1 FROM library_deleted_item d WHERE d.kind='work' AND d.item=route.slug)
                       AND NOT EXISTS (SELECT 1 FROM library_peer_handoff h WHERE h.work=route.slug)"""
                )
            }
            local_routes = {
                row["work"]: row for row in con.execute("SELECT * FROM library_privacy")
                if not library_privacy.blocked(con, row["work"])
                and not library_privacy.protected_route(con, row["work"])
            }
            embed_pages = {}
            for row in con.execute("SELECT work,pages FROM library_embed_pages"):
                pages = safe_json.loads(row["pages"])
                if isinstance(pages, list) and all(isinstance(page, str) for page in pages):
                    embed_pages[row["work"]] = pages
        buf = io.StringIO(newline="")
        csvout = csv.writer(buf)
        csvout.writerow(
            [
                "source_id",
                "old_url",
                "work_id",
                "watch_url",
                "embed_url",
                "disposition",
                "external_page",
            ]
        )
        base = network_runtime.public_origin(team_origin)
        for w in data["works"]:
            kind = routes.get(w["id"])
            prefix = kind + "/" + w["id"] if kind else ""
            local = local_routes.get(w["id"])
            local_settings = library_privacy.decode_settings(local["settings"]) if local is not None else None
            if local is not None and local_settings is None:
                paths = dict(watch=None, embed_url=None)
            elif local is not None and vimeo_privacy.permits(w, local_settings):
                paths = library_privacy.share_paths(w["id"], local, w["id"] in creator_private)
            elif w["id"] in creator_private:
                paths = dict(watch=None, embed_url=None)
            else:
                paths = dict(watch="/watch/" + prefix if kind else None,
                             embed_url="/embed/" + prefix if kind else None)
            for site in embed_pages.get(w["id"], w.get("known_embed_pages", [])) or [""]:
                csvout.writerow(
                    [
                        w["source_id"],
                        w["source_url"],
                        w["id"],
                        base + paths["watch"] if paths["watch"] else "",
                        base + paths["embed_url"] if paths["embed_url"] else "",
                        w["disposition"],
                        site,
                    ]
                )
        return private(Response(
            buf.getvalue(),
            mimetype="text/csv",
            headers={
                "Content-Disposition": "attachment; filename=cueporch-embed-map.csv"
            },
        ))

    @app.get("/operator/library")
    def library_console():
        return render_template(
            "library_console.html", public_url=network_runtime.public_origin(team_origin)
        )

    @app.get("/operator/wordpress-media-picker")
    def wordpress_media_picker():
        response = Response(render_template("wordpress_media_picker.html"), mimetype="text/html")
        response.headers["Cache-Control"] = "no-store"
        response.headers["Content-Security-Policy"] = "frame-ancestors 'none'"
        return response

    @app.get("/operator/videos/<uuid:work>")
    def operator_video(work):
        return render_template("video_details.html", work=str(work), public_url=network_runtime.public_origin(team_origin))

    @app.get("/operator/videos/<uuid:work>/appearance")
    def operator_appearance(work):
        return render_template("video_appearance.html", work=str(work))

    @app.get("/operator/videos/<uuid:work>/languages")
    def operator_languages(work):
        return render_template("video_languages.html", work=str(work))

    @app.get("/operator/videos/<uuid:work>/interactivity")
    def operator_interactivity(work):
        return render_template("video_interactivity.html", work=str(work))

    @app.get("/operator/videos/<uuid:work>/analytics")
    def operator_analytics(work):
        return render_template("video_analytics.html", work=str(work))

    @app.get("/operator/analytics")
    def analytics_dashboard():
        return render_template("analytics_dashboard.html")

    @app.get("/operator/record")
    def record_studio():
        embedded = request.args.get("timeline") == "1"
        response = Response(render_template("record_studio.html", embedded=embedded, **studio_scripts.CONTROLS),
                            mimetype="text/html")
        response.headers["Content-Security-Policy"] = "frame-ancestors 'self'" if embedded else "frame-ancestors 'none'"
        return response

    @app.get("/operator/videos/<uuid:work>/editing")
    def operator_editing(work):
        return render_template("video_editing.html", work=str(work))

    @app.get("/operator/videos/<uuid:work>/timeline")
    def operator_timeline(work):
        return render_template("timeline_studio.html", work=str(work))

    @app.get("/player.js")
    @app.get("/api/player.js")
    def player_sdk():
        asset = "vendor/player-classic.js" if request.path == "/api/player.js" else "ui/embed_player.js"
        response = app.send_static_file(asset)
        response.headers["Access-Control-Allow-Origin"] = "*"
        return response

    @app.get("/api/delivery")
    def delivery_jobs():
        staff()
        with tx(write=False) as con:
            return [
                dict(row)
                for row in con.execute(
                    "SELECT * FROM publication_job ORDER BY rowid DESC"
                )
            ]

    @app.post("/api/delivery/<work_id>")
    def deliver_work(work_id):
        staff()
        read_manifest()
        work = works.get(work_id)
        if not work:
            abort(404)
        try:
            with tx() as con:
                enforce_sharing(con, feature="outbound", work=work_id)
                if not os.environ.get("CUEPORCH_PEERTUBE_ORIGIN"):
                    abort(503, "Configure the PeerTube destination")
                if library_trash.hidden(con, "work", work_id):
                    abort(404)
                public = request.json.get("public", False)
                scheduled = request.json.get("scheduled", 0)
                kind = request.json.get("kind", "work")
                if (
                    type(public) is not bool
                    or kind not in ("work", "meeting")
                    or type(scheduled) not in (float, int)
                    or not math.isfinite(scheduled)
                ):
                    abort(400)
                if public:
                    enforce_sharing(con, settings=library_privacy.DEFAULTS | {"visibility": "public"},
                                    work=work_id)
                uid = library_worker.enqueue(con, work, public, scheduled, kind)
                con.execute(
                    "UPDATE publication_job SET status='queued',error=NULL WHERE id=? AND status='failed'",
                    (uid,),
                )
        except ValueError as exc:
            abort(400, str(exc))
        return {"job": uid}, 202

    @app.post("/api/migration/publish-eligible")
    def publish_eligible_imports():
        staff()
        manifest = read_manifest()
        queued = 0
        with tx() as con:
            enforce_sharing(con, feature="outbound",
                            settings=library_privacy.DEFAULTS | {"visibility": "public"})
            for item in manifest["works"]:
                if (
                    item["provider"] != "vimeo"
                    or library_trash.hidden(con, "work", item["id"])
                    or item.get("source_privacy") not in ("public", "anybody")
                    or item.get("source_embed_policy") not in ("public", "anywhere")
                    or item.get("transfer_issues")
                    or library_privacy.manages_sharing(con, item["id"])
                ):
                    continue
                last = con.execute(
                    "SELECT status,want_public FROM publication_job WHERE work=? ORDER BY rowid DESC LIMIT 1",
                    (item["id"],),
                ).fetchone()
                if last and last[0] == "playable" and not last[1]:
                    enforce_sharing(con, feature="outbound",
                                    settings=library_privacy.DEFAULTS | {"visibility": "public"},
                                    work=item["id"])
                    library_worker.enqueue(con, item, True)
                    queued += 1
        return {"queued": queued}, 202

    library_worker.start(app, root, database, tx, action, apply_routes)
    app.extensions["stop_caption_jobs"] = library_caption_jobs.start(app, root, tx, remember_work)
    app.extensions["stop_account_notices"] = account_notices.start(app, tx, team_origin, public_listing)
    app.extensions["stop_event_series_translation"] = event_series_translation.start(
        app, root, tx,
        lambda con, row, settings, language, translated: event_series_pages.save_translation(
            con, row, settings, language, translated, action
        ),
    )
    app.extensions["stop_ai_drafts"] = start_ai_drafts()
    app.extensions["stop_editor"] = start_editor()
    app.extensions["stop_file_links"] = start_file_links()
    app.extensions["stop_poster_backfill"] = library_thumbnail.start_poster_backfill(app, root, tx, remember_work)
    review_push.start(app, tx, database)
    return app


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("collection", type=Path)
    parser.add_argument("database", type=Path)
    parser.add_argument("institution")
    parser.add_argument(
        "--host",
        default=os.environ.get("CUEPORCH_BIND_HOST", "127.0.0.1"),
        help="Bind host (default: CUEPORCH_BIND_HOST or 127.0.0.1)",
    )
    parser.add_argument("--port", type=int, default=19001)
    parser.add_argument("--simulate", help="Local rehearsal source origin")
    args = parser.parse_args()
    home = args.collection.resolve().parent
    if desktop_workspaces.workspace_identity(home, create=True) is None:
        raise SystemExit(
            "Could not create this workspace's identity file in " + str(home)
        )
    serve(
        create_app(
            args.collection,
            args.database,
            os.environ["CUEPORCH_OPERATOR_KEY"],
            args.institution,
            args.simulate,
        ),
        host=args.host,
        port=args.port,
        threads=network_runtime.http_threads(default=16),
        max_request_body_size=int(
            os.environ.get("CUEPORCH_MAX_UPLOAD_BYTES", str(8 * 1024**3))
        ),
    )
