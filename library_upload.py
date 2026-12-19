"""Ingest local assets into the existing private institutional catalog."""

import errno
import hashlib
import json
import os
import re
import subprocess
import tempfile
import uuid
from threading import Lock
from pathlib import Path, PureWindowsPath

from flask import abort, request
from werkzeug.exceptions import HTTPException

from catalog import build_intake, merge_collection
from cueporch import checksum, work_id
import folder_slack_queue
import library_caption_jobs
import library_details
import library_share
import library_upload_metadata
import projected_media
from dolby_viewing import prepare_dolby_viewing
from library_folder_privacy import closest as folder_privacy
from library_privacy import (
    DEFAULTS, actor_upload_defaults, apply_pending, apply_settings, decode_settings, get_privacy,
    requested_settings,
)
from library_trash import hidden
from media_tools import prepare_hdr_playback, prepare_screening
from review_settings import new_upload
import account_notices
from stock_assets import normalize_upload
import stock_catalog
from team_accounts import actor_id
from team_audit import note
import safe_json

IMAGE_INPUT = {"png": "png_pipe", "jpg": "jpeg_pipe", "jpeg": "jpeg_pipe", "webp": "webp_pipe", "gif": "gif"}
AUDIO_INPUT = {"mp3": "mp3", "wav": "wav", "flac": "flac", "ogg": "ogg", "m4a": "mov"}
VIDEO_INPUT = {"mp4": "mov", "mov": "mov", "webm": "matroska", "mkv": "matroska"}
DOCUMENTS = {"pdf", "docx", "txt"}
SCHEMA = """
CREATE TABLE IF NOT EXISTS library_upload_prepared(
 work TEXT PRIMARY KEY, actor TEXT NOT NULL, folder TEXT, expiry_days INTEGER NOT NULL, released INTEGER NOT NULL DEFAULT 0);
"""


class UploadStorageFull(HTTPException):
    code = 507
    description = "Storage is full. Ask the workspace operator to free space or increase available storage, then retry."


def max_upload_bytes():
    return int(os.environ.get("CUEPORCH_MAX_UPLOAD_BYTES", str(8 * 1024**3)))


def prepare_asset(source, scratch, kind, decoder, progress=None):
    if kind == "video":
        return "screening.mp4", prepare_screening(source, scratch / "screening.mp4", decoder, progress=progress)
    image = kind == "image"
    name = "preview.png" if image else "preview.mp3"
    options = (
        ["-map", "0:v:0", "-frames:v", "1", "-vf",
         "scale='min(1600,iw)':'min(1600,ih)':force_original_aspect_ratio=decrease",
         "-update", "1"]
        if image
        else ["-map", "0:a:0", "-c:a", "libmp3lame", "-q:a", "4"]
    )
    target = scratch / name
    result = subprocess.run(
        ["ffmpeg", "-nostdin", "-v", "error", "-protocol_whitelist", "file,pipe",
         "-f", decoder, "-i", str(source), "-map_metadata", "-1",
         *options, "-threads", "2", str(target)],
        capture_output=True,
    )
    if result.returncode or not target.is_file() or not target.stat().st_size:
        raise ValueError("Unable to decode the supplied file")
    return name, None


def register(app, tx, staff, team_contributor, action, root, database, institution, remember_work, enforce_sharing, *, signing_key):
    preparations = {}
    preparation_lock = Lock()

    def check_folder(con, folder):
        if folder and (
            hidden(con, "folder", folder)
            or not con.execute("SELECT 1 FROM library_folder WHERE id=?", (folder,)).fetchone()
        ):
            abort(404, "The selected folder no longer exists.")

    def upload_receipt(con, uid, kind):
        policy = get_privacy(con, uid) if kind == "video" else None
        settings = decode_settings(policy["settings"]) if policy else None
        pending = kind == "video" and con.execute(
            "SELECT 1 FROM library_privacy_change WHERE work=?", (uid,)
        ).fetchone() is not None
        held = con.execute("SELECT 1 FROM library_upload_prepared WHERE work=? AND released=0", (uid,)).fetchone()
        return dict(id=uid, asset_type=kind, pending=pending, **({"prepared": True} if held else {}),
                    visibility=settings["visibility"] if settings else "private")

    @app.get("/api/library/uploads/<uuid:upload>/preparation")
    def upload_preparation(upload):
        actor = staff()
        with preparation_lock:
            stage = preparations.get((actor, str(upload)))
            if stage is None:
                return {"phase": "receiving"}
            phase, duration, path = stage["phase"], stage.get("duration"), stage.get("path")
        processed = None
        if phase == "optimizing" and duration and path:
            try:
                matches = re.findall(rb"(?m)^out_time_us=(\d+)$", path.read_bytes())
            except FileNotFoundError:
                matches = []
            if matches:
                processed = min(99, round(int(matches[-1]) / (duration * 10_000)))
        return {"phase": phase, "percent": processed}

    @app.put("/api/library/uploads/<uuid:upload>/release")
    def release_upload(upload):
        actor = staff()
        body = request.get_json()
        if not isinstance(body, dict) or "privacy" not in body:
            abort(400, "Confirm the video's sharing settings.")
        privacy = body["privacy"]
        if privacy is not None and not isinstance(privacy, dict):
            abort(400, "Use valid upload privacy settings.")
        with tx() as con:
            uid = work_id(institution, "cueporch-upload", str(upload))
            prepared = con.execute("SELECT * FROM library_upload_prepared WHERE work=? AND actor=?", (uid, actor)).fetchone()
            if prepared is None or hidden(con, "work", uid):
                abort(404)
            if not prepared["released"]:
                placement = con.execute("SELECT folder FROM library_placement WHERE work=?", (uid,)).fetchone()
                if not placement or placement["folder"] != prepared["folder"]:
                    abort(409, "The video's folder changed. Open its details to finish sharing.")
                check_folder(con, prepared["folder"])
                if get_privacy(con, uid) or con.execute("SELECT 1 FROM library_privacy_change WHERE work=?", (uid,)).fetchone():
                    abort(409, "Sharing was changed after preparation. Open the video's details to review it.")
                manifest = json.loads((root / "manifest.json").read_text(encoding="utf8"))
                work = next((item for item in manifest["works"] if item["id"] == uid), None)
                if work is None:
                    abort(404)
                settings, password, _ = upload_privacy(con, actor, prepared["folder"], privacy)
                apply_settings(con, action, work, settings, password, actor=actor)
                apply_pending(con)
                library_share.apply_upload_default(con, uid, settings, prepared["expiry_days"])
                con.execute("UPDATE library_upload_prepared SET released=1 WHERE work=?", (uid,))
            return upload_receipt(con, uid, "video")

    @app.post("/api/library/uploads")
    def upload():
        return upload_request(staff())

    @app.post("/api/team/uploads")
    def contributor_upload():
        member = team_contributor()
        return upload_request(actor_id(member), member["id"])

    def upload_request(actor, member=None):
        try:
            return receive_upload(actor, member)
        except OSError as error:
            if error.errno not in (errno.ENOSPC, errno.EDQUOT):
                raise
            raise UploadStorageFull() from error

    def receive_upload(actor, member):
        request.max_content_length = max_upload_bytes()
        incoming = request.files.get("file")
        if not incoming or not incoming.filename:
            abort(400, "Choose a file to upload.")
        try:
            identity = str(uuid.UUID(request.form.get("upload_id", "")))
        except ValueError:
            abort(400, "The upload identifier is invalid.")
        if member:
            identity = str(uuid.uuid5(uuid.UUID(member), identity))
        stock_asset = request.form.get("stock_asset") or None
        if member and stock_asset:
            abort(403, "Team workspace uploads cannot carry stock metadata.")
        if stock_asset:
            stock_asset = normalize_upload(stock_asset)
        prepare_only = request.form.get("prepare_only") == "1" and not member and not stock_asset
        args = (actor, identity, incoming.filename, request.form.get("folder") or None,
                incoming.save, request.form.get("privacy"), member)
        kwargs = dict(stock_asset=stock_asset, metadata_override=request.form.get(library_upload_metadata.FIELD))
        if not prepare_only:
            return ingest(*args, **kwargs)
        key = actor, identity
        stage = {"phase": "validating"}
        with preparation_lock:
            if key in preparations:
                abort(409, "This upload is already preparing.")
            preparations[key] = stage
        try:
            return ingest(*args, **kwargs, preparation=stage)
        finally:
            with preparation_lock:
                preparations.pop(key)

    def ingest(actor, identity, filename, folder, save, overrides=None, member=None, authorize_import=None,
               stock_asset=None, metadata_override=None, import_settings=None, preparation=None):
        name = PureWindowsPath(filename).name
        name = re.sub(r'[<>:"/\\|?*\x00-\x1f\x7f]', "_", name).strip(" .")
        name_path = Path(name)
        fmt = name_path.suffix.lower().lstrip(".")
        title = name_path.stem[:128].strip()
        if not title:
            abort(400, "The file name must include a title.")
        if fmt in VIDEO_INPUT:
            kind, decoder = "video", VIDEO_INPUT[fmt]
        elif fmt in AUDIO_INPUT:
            kind, decoder = "audio", AUDIO_INPUT[fmt]
        elif fmt in IMAGE_INPUT:
            kind, decoder = "image", IMAGE_INPUT[fmt]
        elif fmt in DOCUMENTS:
            kind, decoder = "document", None
        else:
            abort(415, "Choose MP4, MOV, WebM, MKV, JPEG, PNG, WebP, GIF, MP3, WAV, FLAC, Ogg, M4A, PDF, DOCX, or TXT.")
        if stock_asset and kind == "document":
            abort(400, "Stock metadata is not supported for documents.")
        if authorize_import and kind != "video":
            abort(415, "Choose a supported video file.")
        overrides = overrides if kind == "video" else None
        if member and (folder or overrides is not None or metadata_override is not None or kind != "video"):
            abort(403, "Team workspace uploads are private videos in My Library.")
        metadata = {}
        if kind == "video" and metadata_override is not None:
            if stock_asset:
                abort(400, "Upload metadata overrides are available for direct Library videos.")
            try:
                metadata = library_upload_metadata.validate(safe_json.loads(metadata_override))
            except ValueError:
                abort(400, "Use valid upload metadata.")
        if overrides is not None:
            overrides = safe_json.loads(overrides)
            if not isinstance(overrides, dict):
                abort(400, "Use valid upload privacy settings.")
        provider = "cueporch-upload"
        uid = work_id(institution, provider, identity)
        if authorize_import:
            with tx() as con:
                authorize_import(con)
                check_folder(con, folder)
                if import_settings:
                    upload_privacy(con, actor, folder, import_settings)
                else:
                    enforce_sharing(con, settings=DEFAULTS, folder=folder)
        with tempfile.TemporaryDirectory(dir=database.parent) as tmp:
            scratch = Path(tmp)
            source = scratch / ("original." + fmt)
            save(source)
            if not source.stat().st_size:
                abort(422, "The selected file is empty.")
            digest = checksum(source)
            stock_digest = None
            if stock_asset:
                stock_digest = hashlib.sha256(
                    json.dumps(stock_asset, sort_keys=True, separators=(",", ":")).encode("utf8")
                ).hexdigest()
            keep_source = True
            with tx() as con:
                if authorize_import:
                    authorize_import(con)
                if member:
                    ensure_member(con, member)
                prior, placed = prior_upload(con, uid, digest, stock_digest)
                if placed:
                    if member and not con.execute("SELECT 1 FROM team_owned_work WHERE work=? AND member=?",
                                                  (uid, member)).fetchone():
                        abort(409, "The upload identifier is already in use.")
                    return upload_receipt(con, uid, prior["asset_type"]), 200
                check_folder(con, folder)
                if kind == "video":
                    library_upload_metadata.validate(metadata, con)
                    if not member and not authorize_import and not stock_asset:
                        _, _, defaults = actor_upload_defaults(con, actor)
                        _, folder_metadata = library_upload_metadata.folder_defaults(con, folder)
                        keep_source = (defaults | folder_metadata | metadata).get("keep_source", True)
                    if stock_asset:
                        enforce_sharing(con, settings=DEFAULTS, folder=folder)
                    elif not member and not authorize_import and preparation is None:
                        upload_privacy(con, actor, folder, overrides)

            files = [dict(role="original", path=source.name, format=fmt, name=name[:255])]
            apmp = projected_media.inspect(source) if kind == "video" and decoder == "mov" else None
            duration = None
            if decoder:
                progress = None
                if preparation is not None:
                    with preparation_lock:
                        preparation.update(phase="optimizing", path=scratch / "optimization.log")
                    if kind == "video":
                        progress = preparation
                try:
                    rendition, duration = prepare_asset(source, scratch, kind, decoder, progress)
                except ValueError:
                    abort(422, "CuePorch could not decode the media. Check the file or export another copy.")
                files.append(dict(role="playback", path=rendition, format=Path(rendition).suffix[1:]))
                if kind == "video" and preparation is not None:
                    preparation["phase"] = "finishing"
                if kind == "video" and (hdr := prepare_hdr_playback(source, scratch / "hdr.webm", decoder)):
                    files.append(dict(role="hdr_playback", path=hdr.name, format="webm"))
                    if dolby := prepare_dolby_viewing(source, scratch / "dolby.mp4", decoder):
                        files.append(dict(role="dolby_vision_playback", path=dolby.name, format="mp4"))
            if not keep_source:
                # Only new direct video uploads reach this branch. Keep the input
                # digest for idempotency and retain every prepared viewing rendition.
                files = [entry for entry in files if entry["role"] != "original"]
            staged = build_intake(
                scratch, institution, identity, title, files,
                dict(asset_type=kind, source_creator=actor, source_privacy="private",
                     source_embed_policy="private", duration_seconds=duration,
                     source_upload_sha256=digest,
                     **({"source_apmp": apmp} if apmp else {}),
                     **({"stock_asset": stock_asset,
                         "source_upload_stock": stock_digest} if stock_asset else {})),
                provider=provider,
            )
            with tx() as con:
                if authorize_import:
                    authorize_import(con)
                if member:
                    ensure_member(con, member)
                prior, placed = prior_upload(con, uid, digest, stock_digest)
                if placed:
                    if member and not con.execute("SELECT 1 FROM team_owned_work WHERE work=? AND member=?",
                                                  (uid, member)).fetchone():
                        abort(409, "The upload identifier is already in use.")
                    return upload_receipt(con, uid, prior["asset_type"]), 200
                check_folder(con, folder)
                if kind == "video":
                    if (authorize_import and not import_settings) or stock_asset:
                        enforce_sharing(con, settings=DEFAULTS, folder=folder)
                    if member or (authorize_import and not import_settings) or stock_asset:
                        choices, password = DEFAULTS, None
                    else:
                        if preparation is None:
                            choices, password, defaults = upload_privacy(con, actor, folder, import_settings or overrides)
                        else:
                            _, _, defaults = actor_upload_defaults(con, actor)
                        _, folder_metadata = library_upload_metadata.folder_defaults(con, folder)
                        metadata = defaults | folder_metadata | metadata
                work = prior or merge_collection(staged, root)[uid]
                if member and work.get("source_creator") != actor:
                    abort(409, "The upload identifier is already in use.")
                con.execute("INSERT INTO library_placement(work,folder) VALUES(?,?)", (uid, folder))
                if member:
                    con.execute("INSERT INTO team_owned_work VALUES(?,?)", (uid, member))
                    account_notices.enqueue(con, "uploads", uid, uid, member=member)
                if kind == "video":
                    details = {key: value for key, value in metadata.items() if key in library_upload_metadata.DETAIL_FIELDS}
                    if details:
                        library_details.save_details(con, uid, library_details.details_for(con, work) | details)
                    library_upload_metadata.apply_appearance(con, uid, metadata)
                    if language := metadata.get("auto_caption_language"):
                        requested_member = actor.removeprefix("team:") if actor.startswith("team:") else None
                        library_caption_jobs.queue(con, action, work, (actor, requested_member), require_missing=True,
                                                   target_language=language)
                    new_upload(con, work)
                    expiry_days = metadata.get("link_expiry_days", 0)
                    if preparation is not None:
                        con.execute("INSERT INTO library_upload_prepared(work,actor,folder,expiry_days) VALUES(?,?,?,?)",
                                    (uid, actor, folder, expiry_days))
                    else:
                        apply_settings(con, action, work, choices, password, actor=actor)
                        apply_pending(con)
                        library_share.apply_upload_default(con, uid, choices, expiry_days)
                    if folder:
                        folder_slack_queue.enqueue(con, uid, "upload")
                if kind == "video":
                    note(con, actor, "video_uploaded", uid)
                receipt = upload_receipt(con, uid, kind)
            remember_work(work)
        return receipt, 201

    def ensure_member(con, uid):
        if team_contributor(con)["id"] != uid:
            abort(403)

    def upload_privacy(con, actor, folder, overrides):
        settings, password, metadata = actor_upload_defaults(con, actor)
        rule = folder_privacy(con, folder)
        rule_settings = decode_settings(rule["settings"]) if rule else None
        if rule_settings is not None:
            settings, password = rule_settings, rule["password_hash"]
        elif overrides is not None:
            settings, password = requested_settings(overrides, password)
        enforce_sharing(con, settings=settings, folder=folder)
        return settings, password, metadata

    def prior_upload(con, uid, digest, stock_digest=None):
        manifest = json.loads((root / "manifest.json").read_text(encoding="utf8"))
        prior = next((work for work in manifest["works"] if work["id"] == uid), None)
        if prior is None:
            return None, False
        if prior.get("source_upload_sha256") != digest:
            abort(409, "This upload identifier has already been used for a different file.")
        if prior.get("source_upload_stock") != stock_digest:
            abort(409, "This upload identifier has already been used for a different stock asset.")
        if hidden(con, "work", uid):
            abort(409, "This upload is in Recently deleted. Restore it to use it again.")
        placed = con.execute("SELECT 1 FROM library_placement WHERE work=?", (uid,)).fetchone()
        return prior, placed is not None

    def import_video(actor, identity, filename, folder, save, authorize, *, privacy=None, comments=None):
        settings = DEFAULTS | {"visibility": privacy} if privacy is not None else None
        metadata = json.dumps({"allow_public_comments": comments}) if comments is not None else None
        return ingest(actor, identity, filename, folder, save, authorize_import=authorize,
                      import_settings=settings, metadata_override=metadata)

    stock_catalog.register(app, staff, signing_key, ingest)
    return import_video
