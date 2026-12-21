"""Work version selection keeps the work, public route and earlier viewing copies."""

import os
import tempfile
from pathlib import Path

from filelock import FileLock, Timeout
from flask import abort, request

from catalog import VideoReplacement, attach_hdr_viewing, prepare_retained_hdr, update_video_version, video_version_key
from cueporch import checksum
from dolby_viewing import prepare_dolby_viewing
from library_privacy import dolby_playback, hdr_playback
from library_protected_media import managed
from media_tools import prepare_hdr_playback, prepare_screening
from team_audit import note


def register(app, tx, staff, get_work, root, remember_work, authorize=None):
    def actor_for(con, uid, capability="media", *, require_json=True):
        return (
            authorize(con, uid, capability, require_json=require_json)
            if authorize is not None
            else staff()
        )

    @app.get("/api/library/work/<uid>/versions")
    def video_versions(uid):
        with tx() as con:
            actor_for(con, uid, "media")
            work = get_work(con, uid)
        versions = []
        seen = set()
        for index, version in enumerate(
            [work, *reversed(work.get("versions_history", []))]
        ):
            key = video_version_key(version)
            if key not in seen:
                seen.add(key)
                rendition = hdr_playback(version)
                hdr_status = version.get("hdr_status")
                if rendition:
                    hdr_status = (
                        "HDR ready" if (root / "objects" / rendition["sha256"]).is_file()
                        else "HDR viewing copy unavailable"
                    )
                versions.append(
                    {
                        "key": key,
                        "current": index == 0,
                        "saved_at": version.get("version_saved_at"),
                        "duration_seconds": version.get("duration_seconds"),
                        "hdr_status": hdr_status,
                        **({"source_version": version["source_version"],
                            "source_version_number": version.get("source_version_number")}
                           if version.get("source_version") else {}),
                        "video_files": [
                            f
                            for f in version["files"]
                            if f["role"] in ("playback", "original")
                        ],
                    }
                )
        return versions

    def apply(uid, previous, guard=None, *, actor=None, check_commit=None, **edit):
        with tx() as con:
            if check_commit is not None:
                check_commit(con)
            if guard is not None:
                guard(con)
            get_work(con, uid)
            try:
                updated = update_video_version(root, uid, expected=previous, on_publish=remember_work, **edit)
            except ValueError as error:
                abort(409, str(error))
            if actor:
                operation = "video_version_restored" if "restore_key" in edit else "video_version_replaced"
                note(con, actor, operation, uid)
        return {"current": video_version_key(updated)}

    def validate_replace_target(uid, filename, previous, guard=None):
        extension = Path(filename or "").suffix.lower()
        if extension not in (".mp4", ".mov", ".webm", ".mkv"):
            abort(415, "Choose an MP4, MOV, WebM or MKV video.")
        with tx() as con:
            if guard is not None:
                guard(con)
            work = get_work(con, uid)
            if video_version_key(work) != previous:
                abort(409, "The video changed. Reload the current version.")
        return extension

    def replace_file(uid, filename, previous, save, guard=None, *, actor=None, check_commit=None):
        extension = validate_replace_target(uid, filename, previous, guard)
        with tempfile.TemporaryDirectory(dir=root / "objects") as tmp:
            scratch = Path(tmp)
            source = scratch / ("master" + extension)
            target = scratch / "screening.mp4"
            save(source)
            try:
                duration = prepare_screening(source, target)
            except ValueError as error:
                abort(422, str(error))
            hdr = prepare_hdr_playback(source, scratch / "hdr.webm")
            dolby = prepare_dolby_viewing(source, scratch / "dolby.mp4") if hdr else None
            replacement = VideoReplacement(source, target, duration, hdr_playback=hdr, dolby_vision_playback=dolby)
            return apply(uid, previous, guard, actor=actor, check_commit=check_commit, replacement=replacement)

    def replace(uid, guard=None, *, actor=None, check_commit=None):
        request.max_content_length = int(
            os.environ.get("CUEPORCH_MAX_UPLOAD_BYTES", str(8 * 1024**3))
        )
        original = request.files.get("video")
        filename = original.filename if original and original.filename else ""
        previous = request.form.get("current")
        return replace_file(uid, filename, previous, original.save if original else None, guard,
                            actor=actor, check_commit=check_commit)

    def _chunk_authorize(con, uid):
        return actor_for(con, uid, "media", require_json=request.method not in ("PUT", "DELETE"))

    def _chunk_validate(uid, filename, params):
        previous = params.get("current")
        if not isinstance(previous, str) or not previous:
            abort(400, "Specify the current video version.")
        with tx() as con:
            actor = actor_for(con, uid, "media")
            work = get_work(con, uid)
            if video_version_key(work) != previous:
                abort(409, "The video changed. Reload the current version.")
        extension = Path(filename or "").suffix.lower()
        if extension not in (".mp4", ".mov", ".webm", ".mkv"):
            abort(415, "Choose an MP4, MOV, WebM or MKV video.")
        return actor, {"current": previous}

    def _chunk_complete(uid, filename, params, save, actor):
        return replace_file(
            uid, filename, params["current"], save,
            actor=actor, check_commit=lambda con: actor_for(con, uid, "media"),
        ), 200

    app.extensions.setdefault("upload_target_handlers", {})["replace_version"] = {
        "authorize": _chunk_authorize,
        "validate": _chunk_validate,
        "complete": _chunk_complete,
    }

    @app.post("/api/library/work/<uid>/versions")
    def replace_work_video(uid):
        with tx() as con:
            actor = actor_for(con, uid, "media")
        return replace(uid, actor=actor, check_commit=lambda con: actor_for(con, uid, "media"))

    @app.post("/api/library/work/<uid>/versions/restore")
    def restore_video_version(uid):
        with tx() as con:
            actor = actor_for(con, uid, "media")
        body = request.get_json()
        if not isinstance(body, dict) or not all(
            isinstance(body.get(field), str) for field in ("current", "restore")
        ):
            abort(400, "Choose a retained version to restore.")
        return apply(uid, body["current"], actor=actor,
                     check_commit=lambda con: actor_for(con, uid, "media"), restore_key=body["restore"])

    @app.post("/api/library/work/<uid>/versions/prepare-hdr")
    def prepare_hdr(uid):
        with tx() as con:
            actor_for(con, uid, "media")
        body = request.get_json()
        if not isinstance(body, dict) or not isinstance(body.get("current"), str):
            abort(400, "Choose the current video version.")
        expected = body["current"]

        def current(con):
            work = get_work(con, uid)
            if work.get("asset_type", "video") != "video":
                abort(404)
            if video_version_key(work) != expected:
                abort(409, "The video changed. Reload the current version.")
            if managed(con, uid):
                abort(409, "This video uses protected playback.")
            return work

        with tx() as con:
            current(con)
        try:
            with FileLock(str(root / "objects" / f".{uid}.hdr.lock"), timeout=0):
                with tx() as con:
                    work = current(con)
                def stored(asset):
                    path = root / "objects" / asset["sha256"] if asset else None
                    return path is not None and path.is_file() and checksum(path) == asset["sha256"]

                ready = stored(hdr_playback(work))
                if ready and stored(dolby_playback(work)):
                    return {"hdr_status": "HDR ready"}
                with tempfile.TemporaryDirectory(dir=root / "objects") as tmp:
                    status, files = prepare_retained_hdr(root, work, Path(tmp), verify_original=True, dolby_only=ready)
                    if ready and not files:
                        return {"hdr_status": "HDR ready"}
                    with tx() as con:
                        actor_for(con, uid, "media")
                        current(con)
                        try:
                            updated = attach_hdr_viewing(root, uid, expected, status, files)
                        except ValueError as error:
                            abort(409, str(error))
                        remember_work(updated)
                return {"hdr_status": status}
        except Timeout:
            abort(409, "HDR preparation is already running. Try again after it finishes.")

    return replace
