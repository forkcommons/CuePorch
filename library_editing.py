"""Retain editorial trims as versions and make short animated extracts."""

from io import BytesIO
from pathlib import Path
from subprocess import TimeoutExpired
from tempfile import TemporaryDirectory
from uuid import uuid4

from flask import abort, request, send_file

from catalog import VideoReplacement, update_video_version, video_version_key
from library_interactivity import readable_chapters
from library_languages import save_blob, summary, tracks_for
from media_tools import make_gif, prepare_screening, video_properties
from stock_assets import stock_credit, write_credit_metadata
import subtitles

EMAIL_GIF_MAX_BYTES = 8 * 1024 * 1024


def timed_attachments(work):
    return tracks_for(work, vtt_only=False), readable_chapters(work), summary(work)["original_language"]


def clip_captions(root, tracks, start_ms, end_ms):
    retained = []
    for track in tracks:
        if track["format"] not in ("vtt", "srt"):
            raise ValueError("Convert the subtitle files to WebVTT before trimming.")
        source = root / "objects" / track["sha256"]
        cues = []
        for cue in subtitles.parse(source.read_bytes(), track["format"]):
            first, last = max(start_ms, cue["start"]), min(end_ms, cue["end"])
            if first < last:
                cues.append(dict(cue, start=first - start_ms, end=last - start_ms))
        if cues:
            retained.append(dict(track, format="vtt", **save_blob(root, subtitles.serialize(cues))))
    return tuple(retained)


def clip_chapters(chapters, start_ms, end_ms):
    retained = {}
    for chapter in chapters:
        time = chapter["timecode"] * 1000
        if time >= end_ms:
            break
        # The last chapter active before the cut remains active at its opening.
        offset = time - start_ms
        second = 0 if offset <= 0 else max(1, (offset + 500) // 1000)
        if second * 1000 < end_ms - start_ms:
            retained[second] = dict(chapter, timecode=second)
    return list(retained.values())


def register(app, tx, staff, get_work, root, remember_work, title_for, video_mime, authorize=None):
    def actor_for(con, uid, capability="media"):
        return authorize(con, uid, capability) if authorize is not None else staff()

    def selection(con, uid):
        work = get_work(con, uid)
        if work.get("asset_type", "video") != "video":
            abort(404)
        files = [item for item in work["files"]
                 if item["role"] in ("original", "playback") and item["format"] in video_mime]
        masters = sorted(files, key=lambda item: item["role"] != "original")
        for item in masters:
            source = root / "objects" / item["sha256"]
            length = video_properties(str(source)).get("duration")
            if length and length > 0:
                return work, source, round(length * 1000)
        abort(422, "A readable video with a known duration is required.")

    def email_gif_descriptor(uid, gid, start_ms, end_ms, current=None):
        item = dict(id=gid, start=start_ms, end=end_ms)
        if current is not False:
            item["path"] = f"/email-preview/{uid}/gif/{gid}"
        if current is not None:
            item["current"] = current
        return item

    @app.get("/api/library/work/<uid>/email-gifs")
    def video_email_gifs(uid):
        with tx() as con:
            actor_for(con, uid, "media")
            work = get_work(con, uid)
            version = video_version_key(work)
            if request.args.get("all_versions") == "1":
                rows = con.execute(
                    "SELECT id,start_ms,end_ms,version FROM library_email_gif"
                    " WHERE work=? ORDER BY rowid",
                    (uid,),
                ).fetchall()
                return {"gifs": [
                    email_gif_descriptor(uid, row[0], row[1], row[2], current=row[3] == version)
                    for row in rows
                ]}
            rows = con.execute(
                "SELECT id,start_ms,end_ms FROM library_email_gif"
                " WHERE work=? AND version=? ORDER BY rowid",
                (uid, version),
            ).fetchall()
        return {"gifs": [email_gif_descriptor(uid, row[0], row[1], row[2]) for row in rows]}

    @app.delete("/api/library/work/<uid>/email-gifs/<gid>")
    def video_email_gif_delete(uid, gid):
        with tx() as con:
            actor_for(con, uid, "media")
            get_work(con, uid)
            cursor = con.execute(
                "DELETE FROM library_email_gif WHERE id=? AND work=?", (gid, uid)
            )
            if cursor.rowcount == 0:
                abort(404)
        return "", 204

    @app.post("/api/library/work/<uid>/editing/email-gif")
    def video_edit_email_gif(uid):
        with tx() as con:
            actor_for(con, uid, "media")
        request.max_content_length = 4096
        body = request.get_json()
        if not isinstance(body, dict):
            abort(422, "Choose the start and end of the selection.")
        start_ms, end_ms = body.get("start"), body.get("end")
        with tx() as con:
            work, source, duration = selection(con, uid)
        version = video_version_key(work)
        if body.get("version") != version:
            abort(409, "This cut has changed. Open the editor again.")
        if (type(start_ms) is not int or type(end_ms) is not int
                or not 0 <= start_ms < end_ms <= duration or end_ms - start_ms < 100):
            abort(422, "Choose at least 0.1 seconds within the video.")
        if end_ms - start_ms > 6000:
            abort(422, "A GIF can be up to six seconds long.")
        with TemporaryDirectory(dir=root / "objects") as directory:
            path = Path(directory) / "excerpt.gif"
            try:
                make_gif(source, path, start_ms / 1000, end_ms / 1000)
            except (ValueError, TimeoutExpired):
                abort(422, "Unable to make an animated GIF from this selection.")
            data = path.read_bytes()
        if not data or len(data) > EMAIL_GIF_MAX_BYTES:
            abort(422, "This GIF is too large to save.")
        gid = str(uuid4())
        with tx() as con:
            actor_for(con, uid, "media")
            work = get_work(con, uid)
            if video_version_key(work) != version:
                abort(409, "This cut has changed. Open the editor again.")
            count = con.execute(
                "SELECT COUNT(*) FROM library_email_gif WHERE work=?",
                (uid,),
            ).fetchone()[0]
            if count >= 4:
                abort(409, "Remove a saved GIF before adding another.")
            con.execute(
                "INSERT INTO library_email_gif(id,work,version,start_ms,end_ms,bytes)"
                " VALUES(?,?,?,?,?,?)",
                (gid, uid, version, start_ms, end_ms, data),
            )
        return email_gif_descriptor(uid, gid, start_ms, end_ms)

    @app.get("/api/library/work/<uid>/editing")
    def video_edit_source(uid):
        with tx() as con:
            actor_for(con, uid, "media")
            work, _, duration = selection(con, uid)
            playable = [item for item in work["files"] if item["role"] in ("original", "playback")
                        and item["format"] in video_mime]
            preview = min(playable, key=lambda item: item["role"] != "playback")
            return dict(version=video_version_key(work), duration=duration, title=title_for(con, work),
                        preview=preview["sha256"], tracks=summary(work)["tracks"])

    @app.post("/api/library/work/<uid>/editing/<operation>")
    def video_edit_action(uid, operation):
        with tx() as con:
            actor_for(con, uid, "media")
        if operation not in ("trim", "gif"):
            abort(404)
        request.max_content_length = 4096
        body = request.get_json()
        if not isinstance(body, dict):
            abort(422, "Choose the start and end of the selection.")
        start_ms, end_ms = body.get("start"), body.get("end")
        with tx() as con:
            work, source, duration = selection(con, uid)
        version = video_version_key(work)
        if body.get("version") != version:
            abort(409, "This cut has changed. Open the editor again.")
        if (type(start_ms) is not int or type(end_ms) is not int
                or not 0 <= start_ms < end_ms <= duration or end_ms - start_ms < 100):
            abort(422, "Choose at least 0.1 seconds within the video.")
        if operation == "gif" and end_ms - start_ms > 6000:
            abort(422, "A GIF can be up to six seconds long.")
        if operation == "trim" and start_ms == 0 and end_ms == duration:
            abort(422, "Choose which part of the video to keep.")
        interval = (start_ms / 1000, end_ms / 1000)
        attachments = timed_attachments(work)

        def attachments_unchanged(latest):
            if timed_attachments(latest) != attachments:
                raise ValueError("Captions or chapters changed while rendering. Open the editor again.")

        with TemporaryDirectory(dir=root / "objects") as directory:
            scratch = Path(directory)
            if operation == "gif":
                path = scratch / "excerpt.gif"
                try:
                    make_gif(source, path, *interval)
                except (ValueError, TimeoutExpired):
                    abort(422, "Unable to make an animated GIF from this selection.")
                return send_file(BytesIO(path.read_bytes()), mimetype="image/gif",
                                 as_attachment=True, download_name="cueporch-excerpt.gif", max_age=0)
            original = scratch / "cut.mp4"
            screening = scratch / "screening.mp4"
            tracks, chapters, language = attachments
            try:
                assets = list(work.get("editor_assets", []))
                credit = stock_credit(work, work)
                if credit is not None:
                    assets.append(credit)
                metadata = write_credit_metadata(scratch / "credits.ffmeta", assets)
                prepare_screening(source, original, interval=interval, full_resolution=True,
                                  credit_metadata=metadata)
                length = video_properties(str(original)).get("duration")
                if not length:
                    raise ValueError("No playable frames were rendered from this selection.")
                prepare_screening(original, screening, credit_metadata=metadata)
                captions = clip_captions(root, tracks, start_ms, end_ms)
            except (OSError, ValueError) as error:
                abort(422, f"Unable to save this selection. {error}" if isinstance(error, ValueError)
                      else "A source file could not be read while saving this selection.")
            replacement = VideoReplacement(
                original, screening, length, captions, clip_chapters(chapters, start_ms, end_ms), language,
                editor_assets=assets or None,
            )
            with tx() as con:
                actor_for(con, uid, "media")
                get_work(con, uid)
                try:
                    updated = update_video_version(root, uid, expected=version, replacement=replacement,
                                                   guard=attachments_unchanged)
                except ValueError as error:
                    abort(409, str(error))
                remember_work(updated)
        return dict(current=video_version_key(updated), duration=round(length * 1000))
