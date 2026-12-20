"""Retain and serve an operator-selected thumbnail without changing the media revision."""

import json
import logging
import math
import os
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

from filelock import FileLock
from flask import abort, request, send_file

from cueporch import checksum, dump
import folder_slack_queue
from media_tools import extract_poster, probe_media

LOG = logging.getLogger(__name__)

SCHEMA = """
CREATE TABLE IF NOT EXISTS library_thumbnail(
 work TEXT PRIMARY KEY, object TEXT NOT NULL, changed REAL NOT NULL,
 synced INTEGER NOT NULL DEFAULT 0, attempted REAL NOT NULL DEFAULT 0, error TEXT);
"""


def selected_thumbnail(con, work):
    row = con.execute(
        "SELECT object FROM library_thumbnail WHERE work=?", (work["id"],)
    ).fetchone()
    if row:
        return row["object"]
    poster = next((f for f in work["files"] if f["role"] == "poster"), None)
    if poster:
        return poster["sha256"]
    fallback = work.get("poster")
    return fallback if isinstance(fallback, str) and fallback else None


def store_auto_poster(con, root, uid, source_jpeg):
    """Store an auto-extracted poster JPEG without overwriting an operator choice."""
    digest = checksum(source_jpeg)
    target = root / "objects" / digest
    if not target.exists():
        objects = root / "objects"
        objects.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(dir=objects, prefix=".poster-", delete=False) as staged:
            staged_path = Path(staged.name)
        try:
            staged_path.write_bytes(Path(source_jpeg).read_bytes())
            if not target.exists():
                os.replace(staged_path, target)
            else:
                staged_path.unlink(missing_ok=True)
        except BaseException:
            staged_path.unlink(missing_ok=True)
            raise
    con.execute(
        """INSERT OR IGNORE INTO library_thumbnail(work,object,changed,synced)
           VALUES(?,?,?,0)""",
        (uid, digest, time.time()),
    )
    return digest


def _playable_source(root, work):
    files = work.get("files") or []
    for role in ("playback", "sdr_playback", "original"):
        for item in files:
            if item.get("role") != role:
                continue
            digest = item.get("sha256")
            if not digest:
                continue
            path = root / "objects" / digest
            if path.is_file() and path.stat().st_size > 0:
                return path, item.get("format")
    return None, None


def _decoder_for_format(fmt):
    mapping = {"mp4": "mov", "mov": "mov", "m4v": "mov", "webm": "matroska", "mkv": "matroska"}
    return mapping.get((fmt or "").lower().lstrip("."))


def backfill_posters_and_durations(root, tx, remember_work=None, *, stop_event=None, logger=None):
    """Idempotently extract missing posters and durations for existing video works."""
    root = Path(root)
    log = logger or LOG
    manifest_path = root / "manifest.json"
    summary = {"scanned": 0, "posters_created": 0, "durations_updated": 0, "skipped": 0, "failed": 0}
    if not manifest_path.is_file():
        return summary
    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf8"))
    except (OSError, ValueError):
        return summary
    candidates = []
    with tx(write=False) as con:
        try:
            deleted = {
                row[0] for row in con.execute("SELECT item FROM library_deleted_item WHERE kind='work'")
            }
        except Exception:
            deleted = set()
        for work in manifest.get("works") or []:
            if stop_event is not None and stop_event.is_set():
                return summary
            if work.get("asset_type", "video") != "video":
                continue
            uid = work.get("id")
            if not uid or uid in deleted:
                continue
            summary["scanned"] += 1
            duration = work.get("duration_seconds")
            has_duration = (
                isinstance(duration, (int, float))
                and not isinstance(duration, bool)
                and math.isfinite(duration)
                and duration >= 0
            )
            thumb = selected_thumbnail(con, work)
            has_poster = bool(thumb and (root / "objects" / thumb).is_file())
            if has_duration and has_poster:
                summary["skipped"] += 1
                continue
            candidates.append((uid, not has_duration, not has_poster))
    if not candidates:
        return summary
    objects_dir = root / "objects"
    objects_dir.mkdir(parents=True, exist_ok=True)
    for uid, need_duration, need_poster in candidates:
        if stop_event is not None and stop_event.is_set():
            break
        try:
            current_manifest = json.loads(manifest_path.read_text(encoding="utf8"))
            work = next((item for item in current_manifest.get("works") or [] if item.get("id") == uid), None)
            if work is None:
                continue
            source, fmt = _playable_source(root, work)
            if source is None:
                summary["skipped"] += 1
                continue
            decoder = _decoder_for_format(fmt)
            format_args = ("-f", decoder) if decoder else ()
            duration = work.get("duration_seconds") if not need_duration else None
            probed_duration = None
            if need_duration or need_poster:
                props = probe_media(source, decoder=format_args, stopping=stop_event)
                if props.get("duration") is not None:
                    probed_duration = props["duration"]
                    duration = probed_duration
            poster_digest = None
            with tempfile.TemporaryDirectory(dir=objects_dir) as tmp:
                poster_file = Path(tmp) / "poster.jpg"
                extracted = False
                if need_poster:
                    extracted = extract_poster(
                        source, poster_file, input_format=decoder, duration=duration, stopping=stop_event
                    )
                if extracted:
                    with tx() as con:
                        poster_digest = store_auto_poster(con, root, uid, poster_file)
            if (need_duration and probed_duration is not None) or (need_poster and poster_digest is not None):
                updated_work = None
                with FileLock(str(root / ".catalog.lock"), timeout=30):
                    latest = json.loads(manifest_path.read_text(encoding="utf8"))
                    target_work = next((item for item in latest.get("works") or [] if item.get("id") == uid), None)
                    if target_work is not None:
                        changed = False
                        if need_duration and probed_duration is not None and target_work.get("duration_seconds") is None:
                            target_work["duration_seconds"] = probed_duration
                            summary["durations_updated"] += 1
                            changed = True
                        if need_poster and poster_digest is not None:
                            existing_poster = target_work.get("poster")
                            if not existing_poster or not (root / "objects" / existing_poster).is_file():
                                target_work["poster"] = poster_digest
                                summary["posters_created"] += 1
                                changed = True
                        if changed:
                            dump(manifest_path, latest)
                            updated_work = target_work
                if updated_work is not None and remember_work is not None:
                    remember_work(updated_work)
            elif need_duration or need_poster:
                summary["failed"] += 1
        except InterruptedError:
            break
        except Exception as exc:
            summary["failed"] += 1
            log.debug("Poster/duration backfill skipped work %s: %s", uid, exc)
    return summary


def start_poster_backfill(app, root, tx, remember_work=None):
    """Run idempotent poster/duration backfill in a background thread on startup."""
    enabled = os.environ.get("CUEPORCH_AUTO_BACKFILL_POSTERS", "1").strip().lower()
    if enabled in ("0", "false", "no", "off"):
        return lambda: None
    stop_event = threading.Event()

    def run():
        try:
            backfill_posters_and_durations(root, tx, remember_work, stop_event=stop_event, logger=app.logger)
        except Exception as exc:
            app.logger.debug("Background poster backfill failed: %s", exc)

    thread = threading.Thread(target=run, name="cueporch-poster-backfill", daemon=True)
    thread.start()

    def stop():
        stop_event.set()
        thread.join(timeout=5)

    return stop


def thumbnail_type(path):
    with path.open("rb") as stream:
        header = stream.read(16)
    if header[:4] == b"RIFF" and header[8:12] == b"WEBP":
        return "image/webp"
    kinds = {"png": b"\x89PNG", "jpeg": b"\xff\xd8"}
    return next(("image/" + kind for kind, prefix in kinds.items() if header.startswith(prefix)), None)


def register(app, tx, staff, get_work, root, authorize=None):
    def actor_for(con, uid, capability):
        return authorize(con, uid, capability) if authorize is not None else staff()

    @app.get("/api/library/work/<uid>/thumbnail")
    def show_thumbnail(uid):
        with tx() as con:
            actor_for(con, uid, "details")
            work = get_work(con, uid)
            digest = selected_thumbnail(con, work)
        if not digest:
            abort(404)
        path = root / "objects" / digest
        if not path.is_file():
            abort(404)
        media_type = thumbnail_type(path)
        if not media_type:
            abort(415, "The stored thumbnail uses an unsupported format.")
        response = send_file(path, mimetype=media_type)
        response.cache_control.no_store = True
        response.cache_control.private = True
        return response

    @app.post("/api/library/work/<uid>/thumbnail")
    def set_thumbnail(uid):
        with tx() as con:
            actor_for(con, uid, "media")
        request.max_content_length = 20 * 1024**2
        upload = request.files.get("image")
        body = request.get_json(silent=True) if upload is None else None
        source = None
        position = None
        if upload is None:
            if not isinstance(body, dict):
                abort(400, "Choose an image or a video frame.")
            position = body.get("seconds")
            if (
                isinstance(position, bool)
                or not isinstance(position, (int, float))
                or not 0 <= position <= 30 * 86400
                or not math.isfinite(position)
            ):
                abort(400, "Choose a valid timestamp.")
            with tx() as con:
                work = get_work(con, uid)
                source = next(
                    (
                        f
                        for f in work["files"]
                        if f["sha256"] == body.get("media")
                        and f["role"] in ("playback", "original")
                    ),
                    None,
                )
                if not source:
                    abort(409, "Reload the current video before choosing a frame.")
        with tempfile.TemporaryDirectory(dir=root / "objects") as tmp:
            scratch = Path(tmp)
            if upload is not None:
                incoming = scratch / "image"
                upload.save(incoming)
                with incoming.open("rb") as stream:
                    header = stream.read(16)
                if header.startswith(b"\x89PNG\r\n\x1a\n"):
                    input_args = ["-f", "png_pipe", "-i", str(incoming)]
                elif header.startswith(b"\xff\xd8"):
                    input_args = ["-f", "jpeg_pipe", "-i", str(incoming)]
                elif header[:4] == b"RIFF" and header[8:12] == b"WEBP":
                    input_args = ["-f", "webp_pipe", "-i", str(incoming)]
                else:
                    abort(415, "Choose a JPEG, PNG or WebP image.")
            else:
                input_args = [
                    "-ss",
                    f"{position:.3f}",
                    "-i",
                    str(root / "objects" / source["sha256"]),
                ]
            output = scratch / "thumbnail.jpg"
            try:
                result = subprocess.run(
                    [
                        "ffmpeg",
                        "-nostdin",
                        "-hide_banner",
                        "-v",
                        "error",
                        "-protocol_whitelist",
                        "file,pipe",
                        "-threads",
                        "2",
                        *input_args,
                        "-map",
                        "0:V:0",
                        "-frames:v",
                        "1",
                        "-map_metadata",
                        "-1",
                        "-vf",
                        "scale=w='min(960,iw)':h='min(960,ih)':force_original_aspect_ratio=decrease:force_divisible_by=2",
                        "-q:v",
                        "3",
                        "-threads",
                        "2",
                        "-update",
                        "1",
                        str(output),
                    ],
                    capture_output=True,
                    timeout=60,
                )
            except subprocess.TimeoutExpired:
                abort(422, "The selected thumbnail could not be decoded in time.")
            if result.returncode or not output.is_file() or not output.stat().st_size:
                abort(422, "Unable to extract a thumbnail from the selected media.")
            digest = checksum(output)
            with tx() as con:
                actor_for(con, uid, "media")
                work = get_work(con, uid)
                if source is not None and source not in work["files"]:
                    abort(409, "The current video changed. Choose the frame again.")
                target = root / "objects" / digest
                if not target.exists():
                    os.replace(output, target)
                changed = con.execute(
                    """INSERT INTO library_thumbnail(work,object,changed) VALUES(?,?,?)
                       ON CONFLICT(work) DO UPDATE SET object=excluded.object,
                         changed=excluded.changed,synced=0,attempted=0,error=NULL
                       WHERE library_thumbnail.object<>excluded.object""",
                    (uid, digest, time.time()),
                )
                if changed.rowcount:
                    folder_slack_queue.enqueue(con, uid, "edit")
        return "", 204


def _cli(argv=None):
    import sqlite3
    from contextlib import closing, contextmanager

    args = list(sys.argv[1:] if argv is None else argv)
    if len(args) != 3 or args[0] != "backfill":
        print("Usage: python library_thumbnail.py backfill <collection> <database>", file=sys.stderr)
        return 2
    collection = Path(args[1])
    database = Path(args[2])

    @contextmanager
    def tx(write=True):
        with closing(sqlite3.connect(database, timeout=30)) as con:
            con.row_factory = sqlite3.Row
            if write:
                con.execute(SCHEMA)
                with con:
                    yield con
            else:
                yield con

    result = backfill_posters_and_durations(collection, tx)
    print(json.dumps(result))
    return 0


if __name__ == "__main__":
    raise SystemExit(_cli())
