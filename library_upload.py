"""Ingest local assets into the existing private institutional catalog."""

import errno
import hashlib
import json
import logging
import os
import queue
import re
import subprocess
import tempfile
import threading
import time
import uuid
from threading import Lock
from pathlib import Path, PureWindowsPath

from filelock import FileLock
from flask import abort, request
from werkzeug.exceptions import HTTPException

from catalog import build_intake, merge_collection, store_rendition
from cueporch import checksum, dump, work_id
import folder_slack_queue
import library_caption_jobs
import library_details
import library_share
import library_thumbnail
import library_upload_metadata
import projected_media
from dolby_viewing import prepare_dolby_viewing
from library_folder_privacy import closest as folder_privacy
from library_privacy import (
    DEFAULTS, actor_upload_defaults, apply_pending, apply_settings, decode_settings, get_privacy,
    requested_settings,
)
from library_trash import hidden
from media_tools import (
    extract_poster, format_duration, prepare_hdr_playback, prepare_screening, probe_media,
)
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
CREATE TABLE IF NOT EXISTS library_upload_transcode(
 work TEXT PRIMARY KEY,
 source_sha256 TEXT NOT NULL,
 decoder TEXT NOT NULL,
 keep_source INTEGER NOT NULL DEFAULT 1,
 status TEXT NOT NULL,
 error TEXT,
 created_at REAL NOT NULL,
 updated_at REAL NOT NULL
);
"""
LOG = logging.getLogger(__name__)


def async_transcode_enabled():
    value = os.environ.get("CUEPORCH_ASYNC_UPLOAD_TRANSCODE", "1").strip().lower()
    return value not in ("0", "false", "no", "off")


def async_transcode_min_seconds():
    try:
        return max(0.0, float(os.environ.get("CUEPORCH_ASYNC_TRANSCODE_MIN_SECONDS", "15")))
    except ValueError:
        return 15.0


def async_transcode_min_bytes():
    try:
        return max(0, int(os.environ.get("CUEPORCH_ASYNC_TRANSCODE_MIN_BYTES", str(15 * 1024 * 1024))))
    except ValueError:
        return 15 * 1024 * 1024


def async_transcode_workers():
    try:
        raw = int(os.environ.get("CUEPORCH_UPLOAD_TRANSCODE_WORKERS", "2"))
    except ValueError:
        raw = 2
    return max(1, min(4, raw))


def should_transcode_async(kind, source_size, duration, preparation):
    if kind != "video" or preparation is not None or not async_transcode_enabled():
        return False
    if source_size > async_transcode_min_bytes():
        return True
    if duration is not None and duration > async_transcode_min_seconds():
        return True
    return False


def _sha256_referenced(manifest, digest):
    for work in manifest.get("works") or []:
        for entry in work.get("files") or []:
            if entry.get("sha256") == digest:
                return True
        for version in work.get("versions_history") or []:
            for entry in version.get("files") or []:
                if entry.get("sha256") == digest:
                    return True
    return False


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
    transcode_queue = queue.Queue()
    transcode_stop = threading.Event()
    transcode_lock = Lock()
    transcode_active = set()
    transcode_workers = []

    def manifest_work(uid):
        manifest_path = root / "manifest.json"
        if not manifest_path.is_file():
            return None
        try:
            manifest = json.loads(manifest_path.read_text(encoding="utf8"))
        except (OSError, ValueError):
            return None
        return next((item for item in manifest.get("works") or [] if item["id"] == uid), None)

    def transcode_state(con, uid, work=None):
        row = con.execute(
            "SELECT status, error FROM library_upload_transcode WHERE work=?", (uid,)
        ).fetchone()
        if row:
            return row["status"], row["error"]
        status = work.get("transcode_status") if work else None
        return status, None

    def set_manifest_transcode_status(uid, source_sha256, status):
        manifest_path = root / "manifest.json"
        if not manifest_path.is_file():
            return None
        updated = None
        with FileLock(str(root / ".catalog.lock"), timeout=30):
            manifest = json.loads(manifest_path.read_text(encoding="utf8"))
            work = next((item for item in manifest.get("works") or [] if item["id"] == uid), None)
            if work is None:
                return None
            if not any(
                f.get("role") == "original" and f.get("sha256") == source_sha256
                for f in work.get("files") or []
            ):
                return None
            work["transcode_status"] = status
            dump(manifest_path, manifest)
            updated = work
        if updated is not None:
            remember_work(updated)
        return updated

    def enqueue_transcode(uid, source_sha256, decoder, keep_source):
        if transcode_stop.is_set():
            return
        key = (uid, source_sha256)
        with transcode_lock:
            if key in transcode_active:
                return
            transcode_active.add(key)
        transcode_queue.put((uid, source_sha256, decoder, bool(keep_source)))

    def process_transcode(uid, source_sha256, decoder, keep_source):
        with tx() as con:
            if hidden(con, "work", uid):
                con.execute(
                    "UPDATE library_upload_transcode SET status='failed', error=?, updated_at=? "
                    "WHERE work=? AND source_sha256=?",
                    ("Work deleted before transcoding finished.", time.time(), uid, source_sha256),
                )
                return
            current = manifest_work(uid)
            if current is None:
                return
            if not any(
                f.get("role") == "original" and f.get("sha256") == source_sha256
                for f in current.get("files") or []
            ):
                has_playback = any(f.get("role") == "playback" for f in current.get("files") or [])
                con.execute(
                    "UPDATE library_upload_transcode SET status=?, error=NULL, updated_at=? "
                    "WHERE work=? AND source_sha256=?",
                    ("ready" if has_playback else "failed", time.time(), uid, source_sha256),
                )
                return
        source_path = root / "objects" / source_sha256
        if not source_path.is_file():
            with tx() as con:
                con.execute(
                    "UPDATE library_upload_transcode SET status='failed', error=?, updated_at=? "
                    "WHERE work=? AND source_sha256=?",
                    ("Original media object is missing.", time.time(), uid, source_sha256),
                )
            set_manifest_transcode_status(uid, source_sha256, "failed")
            return
        try:
            with tempfile.TemporaryDirectory(dir=root / "objects") as tmp:
                scratch = Path(tmp)
                target = scratch / "screening.mp4"
                encoded_duration = prepare_screening(source_path, target, decoder, stopping=transcode_stop)
                extra_renditions = []
                if hdr := prepare_hdr_playback(source_path, scratch / "hdr.webm", decoder):
                    extra_renditions.append(("hdr_playback", hdr))
                    if dolby := prepare_dolby_viewing(source_path, scratch / "dolby.mp4", decoder):
                        extra_renditions.append(("dolby_vision_playback", dolby))
                if transcode_stop.is_set():
                    raise InterruptedError("The service is closing.")
                with tx(write=False) as con:
                    if hidden(con, "work", uid):
                        return
                manifest_path = root / "manifest.json"
                updated = None
                unlink_source = False
                with FileLock(str(root / ".catalog.lock"), timeout=30):
                    manifest = json.loads(manifest_path.read_text(encoding="utf8"))
                    work = next((item for item in manifest.get("works") or [] if item["id"] == uid), None)
                    if work is None or not any(
                        f.get("role") == "original" and f.get("sha256") == source_sha256
                        for f in work.get("files") or []
                    ):
                        return
                    playback_entry = store_rendition(root, "playback", target)
                    stored_extra = [store_rendition(root, role, path) for role, path in extra_renditions]
                    replaced_roles = {"playback", "hdr_playback", "dolby_vision_playback"}
                    files = [entry for entry in work.get("files") or [] if entry.get("role") not in replaced_roles]
                    if not keep_source:
                        files = [
                            entry for entry in files
                            if not (entry.get("role") == "original" and entry.get("sha256") == source_sha256)
                        ]
                    files.append(playback_entry)
                    files.extend(stored_extra)
                    work["files"] = files
                    if encoded_duration is not None:
                        work["duration_seconds"] = encoded_duration
                    work["transcode_status"] = "ready"
                    if not keep_source and not _sha256_referenced(manifest, source_sha256):
                        unlink_source = True
                    dump(manifest_path, manifest)
                    updated = work
                if unlink_source:
                    try:
                        source_path.unlink(missing_ok=True)
                    except OSError:
                        pass
                with tx() as con:
                    con.execute(
                        "UPDATE library_upload_transcode SET status='ready', error=NULL, updated_at=? "
                        "WHERE work=? AND source_sha256=?",
                        (time.time(), uid, source_sha256),
                    )
                if updated is not None:
                    remember_work(updated)
        except InterruptedError:
            return
        except Exception as exc:
            message = str(exc).strip()[:240] or type(exc).__name__
            LOG.warning("Background upload transcode failed for %s: %s", uid, message)
            try:
                with tx() as con:
                    con.execute(
                        "UPDATE library_upload_transcode SET status='failed', error=?, updated_at=? "
                        "WHERE work=? AND source_sha256=?",
                        (message, time.time(), uid, source_sha256),
                    )
            except Exception:
                pass
            try:
                set_manifest_transcode_status(uid, source_sha256, "failed")
            except Exception:
                pass

    def worker_loop():
        while not transcode_stop.is_set():
            item = transcode_queue.get()
            try:
                if item is None:
                    return
                uid, source_sha256, decoder, keep_source = item
                try:
                    process_transcode(uid, source_sha256, decoder, keep_source)
                finally:
                    with transcode_lock:
                        transcode_active.discard((uid, source_sha256))
            finally:
                transcode_queue.task_done()

    def recover_pending_transcodes():
        try:
            with tx(write=False) as con:
                pending = con.execute(
                    "SELECT work, source_sha256, decoder, keep_source FROM library_upload_transcode "
                    "WHERE status IN ('queued', 'processing') ORDER BY created_at"
                ).fetchall()
        except Exception:
            return
        for row in pending:
            if transcode_stop.is_set():
                return
            enqueue_transcode(row["work"], row["source_sha256"], row["decoder"], bool(row["keep_source"]))

    worker_count = async_transcode_workers()
    for index in range(worker_count):
        thread = threading.Thread(
            target=worker_loop, name=f"cueporch-upload-transcode-{index + 1}", daemon=True
        )
        thread.start()
        transcode_workers.append(thread)

    recovery_thread = threading.Thread(
        target=recover_pending_transcodes, name="cueporch-upload-transcode-recovery", daemon=True
    )
    recovery_thread.start()

    def stop_transcode():
        if transcode_stop.is_set():
            return
        transcode_stop.set()
        for _ in transcode_workers:
            transcode_queue.put(None)
        recovery_thread.join(timeout=2)
        for thread in transcode_workers:
            thread.join(timeout=5)

    app.extensions["stop_upload_transcode"] = stop_transcode

    def check_folder(con, folder):
        if folder and (
            hidden(con, "folder", folder)
            or not con.execute("SELECT 1 FROM library_folder WHERE id=?", (folder,)).fetchone()
        ):
            abort(404, "The selected folder no longer exists.")

    def upload_receipt(con, uid, kind, work=None):
        policy = get_privacy(con, uid) if kind == "video" else None
        settings = decode_settings(policy["settings"]) if policy else None
        pending = kind == "video" and con.execute(
            "SELECT 1 FROM library_privacy_change WHERE work=?", (uid,)
        ).fetchone() is not None
        held = con.execute("SELECT 1 FROM library_upload_prepared WHERE work=? AND released=0", (uid,)).fetchone()
        receipt = dict(
            id=uid, asset_type=kind, pending=pending, **({"prepared": True} if held else {}),
            visibility=settings["visibility"] if settings else "private",
        )
        if kind == "video":
            target = work if work is not None else manifest_work(uid)
            duration = target.get("duration_seconds") if target else None
            status, _ = transcode_state(con, uid, target)
            poster = library_thumbnail.selected_thumbnail(con, target) if target else None
            receipt.update(
                duration_seconds=duration,
                duration_label=format_duration(duration),
                transcode_status=status,
                poster_url=f"/media/poster/{uid}" if poster else None,
            )
        return receipt

    @app.get("/api/library/work/<uid>/transcode")
    def work_transcode_status(uid):
        staff()
        with tx(write=False) as con:
            if hidden(con, "work", uid):
                abort(404)
            target = manifest_work(uid)
            if target is None:
                abort(404)
            status, error = transcode_state(con, uid, target)
            duration = target.get("duration_seconds")
            poster = library_thumbnail.selected_thumbnail(con, target)
        return {
            "id": uid,
            "transcode_status": status or "ready",
            "error": error,
            "duration_seconds": duration,
            "duration_label": format_duration(duration),
            "poster_url": f"/media/poster/{uid}" if poster else None,
        }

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
            transcode_status = None
            poster_path = scratch / "poster.jpg"
            poster_digest = None
            poster_ok = False
            use_async = False
            if decoder:
                source_size = source.stat().st_size
                if kind == "video":
                    probed = probe_media(source, decoder=("-f", decoder))
                    duration = probed.get("duration")
                    use_async = should_transcode_async(kind, source_size, duration, preparation)
                    poster_ok = extract_poster(source, poster_path, input_format=decoder, duration=duration)
                    if use_async:
                        if not probed.get("width"):
                            abort(422, "CuePorch could not decode the media. Check the file or export another copy.")
                        transcode_status = "processing"
                        poster_digest = checksum(poster_path) if poster_ok else None
                if not use_async:
                    progress = None
                    if preparation is not None:
                        with preparation_lock:
                            preparation.update(phase="optimizing", path=scratch / "optimization.log")
                        if kind == "video":
                            progress = preparation
                    try:
                        rendition, encoded_duration = prepare_asset(source, scratch, kind, decoder, progress)
                    except ValueError:
                        abort(422, "CuePorch could not decode the media. Check the file or export another copy.")
                    if encoded_duration is not None:
                        duration = encoded_duration
                    files.append(dict(role="playback", path=rendition, format=Path(rendition).suffix[1:]))
                    if kind == "video" and preparation is not None:
                        preparation["phase"] = "finishing"
                    if kind == "video":
                        transcode_status = "ready"
                        if poster_ok:
                            poster_digest = checksum(poster_path)
                        if hdr := prepare_hdr_playback(source, scratch / "hdr.webm", decoder):
                            files.append(dict(role="hdr_playback", path=hdr.name, format="webm"))
                            if dolby := prepare_dolby_viewing(source, scratch / "dolby.mp4", decoder):
                                files.append(dict(role="dolby_vision_playback", path=dolby.name, format="mp4"))
            if not keep_source and not use_async:
                # Only new direct video uploads reach this branch. Keep the input
                # digest for idempotency and retain every prepared viewing rendition.
                # For async transcodes the original is retained until screening.mp4 finishes.
                files = [entry for entry in files if entry["role"] != "original"]
            staged = build_intake(
                scratch, institution, identity, title, files,
                dict(asset_type=kind, source_creator=actor, source_privacy="private",
                     source_embed_policy="private", duration_seconds=duration,
                     source_upload_sha256=digest,
                     **({"transcode_status": transcode_status} if transcode_status else {}),
                     **({"poster": poster_digest} if poster_digest else {}),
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
                    return upload_receipt(con, uid, prior["asset_type"], prior), 200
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
                    if poster_ok and poster_path.is_file():
                        library_thumbnail.store_auto_poster(con, root, uid, poster_path)
                    if use_async:
                        now = time.time()
                        con.execute(
                            """INSERT OR REPLACE INTO library_upload_transcode
                               (work, source_sha256, decoder, keep_source, status, error, created_at, updated_at)
                               VALUES(?,?,?,?,?,?,?,?)""",
                            (uid, digest, decoder, 1 if keep_source else 0, "processing", None, now, now),
                        )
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
                receipt = upload_receipt(con, uid, kind, work)
            remember_work(work)
            if use_async:
                enqueue_transcode(uid, digest, decoder, keep_source)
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
